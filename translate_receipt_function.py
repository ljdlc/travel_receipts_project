# =======================================
# translate_receipt_function.py (DROP-IN)
# =======================================
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import azure.functions as func
import requests
from azure.storage.blob import BlobServiceClient


TRANSLATOR_ENDPOINT = os.environ.get(
    "TRANSLATOR_ENDPOINT", "https://api.cognitive.microsofttranslator.com/"
)
TRANSLATOR_KEY = os.environ["TRANSLATOR_KEY"]
TRANSLATOR_REGION = os.environ["TRANSLATOR_REGION"]
TRANSLATE_TO = os.environ.get("TRANATE_TO", None) or os.environ.get("TRANSLATE_TO", "en")

# Your containers (match your storage layout)
RAW_CONTAINER = os.environ.get("RAW_CONTAINER", "raw")
OUTPUT_CONTAINER = os.environ.get("OUTPUT_CONTAINER", "output")
DOC_INT_OUTPUT_CONTAINER = os.environ.get("DOC_INT_OUTPUT_CONTAINER", "doc-int-output")
TRANSLATED_CONTAINER = os.environ.get("TRANSLATED_CONTAINER", "translated")
CURATED_CONTAINER = os.environ.get("CURATED_CONTAINER", "curated")
PROCESSED_CONTAINER = os.environ.get("PROCESSED_CONTAINER", "processed")


# ----------------------------
# Translator helpers
# ----------------------------
def translate_texts(
    texts: List[str],
    to_lang: str = "en",
    from_lang: Optional[str] = None,
) -> List[str]:
    safe_texts = [t if t is not None else "" for t in texts]
    if not any(t.strip() for t in safe_texts):
        return ["" for _ in safe_texts]

    url = f"{TRANSLATOR_ENDPOINT.rstrip('/')}/translate"
    params = {"api-version": "3.0", "to": to_lang}
    if from_lang:
        params["from"] = from_lang

    headers = {
        "Ocp-Apim-Subscription-Key": TRANSLATOR_KEY,
        "Ocp-Apim-Subscription-Region": TRANSLATOR_REGION,
        "Content-Type": "application/json",
    }
    body = [{"text": t} for t in safe_texts]

    resp = requests.post(url, params=params, headers=headers, json=body, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    out: List[str] = []
    for item in data:
        translations = item.get("translations") or []
        out.append(translations[0].get("text", "") if translations else "")
    return out


def chunk_text(text: str, max_chars: int = 4000) -> List[str]:
    if not text:
        return [""]

    chunks: List[str] = []
    buf: List[str] = []
    buf_len = 0

    for line in text.splitlines(keepends=True):
        if buf_len + len(line) > max_chars and buf:
            chunks.append("".join(buf))
            buf = [line]
            buf_len = len(line)
        else:
            buf.append(line)
            buf_len += len(line)

    if buf:
        chunks.append("".join(buf))

    return chunks


def translate_long_text(text: str) -> str:
    parts = chunk_text(text, max_chars=4000)
    translated_parts = translate_texts(parts, to_lang=TRANSLATE_TO)
    return "".join(translated_parts)


# ----------------------------
# DI JSON parsing helpers
# ----------------------------
def safe_get(d: Any, path: List[Any], default=None):
    cur = d
    for key in path:
        if isinstance(key, int):
            if not isinstance(cur, list) or key >= len(cur):
                return default
            cur = cur[key]
        else:
            if not isinstance(cur, dict) or key not in cur:
                return default
            cur = cur[key]
    return cur


def get_doc_fields(di_json: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    docs = di_json.get("documents")
    if not isinstance(docs, list) or not docs:
        return None
    doc0 = docs[0]
    if not isinstance(doc0, dict):
        return None
    fields = doc0.get("fields")
    return fields if isinstance(fields, dict) else None


def get_string_field(fields: Dict[str, Any], name: str) -> Optional[str]:
    f = fields.get(name)
    if not isinstance(f, dict):
        return None
    return f.get("value_string") or f.get("content")


def get_date_field(fields: Dict[str, Any], name: str) -> Optional[str]:
    f = fields.get(name)
    if not isinstance(f, dict):
        return None
    return f.get("value_date") or f.get("content")


def get_currency_amount(fields: Dict[str, Any], name: str) -> Optional[float]:
    f = fields.get(name)
    if not isinstance(f, dict):
        return None
    amt = safe_get(f, ["value_currency", "amount"])
    return float(amt) if isinstance(amt, (int, float)) else None


def get_currency_code(fields: Dict[str, Any], name: str) -> Optional[str]:
    f = fields.get(name)
    if not isinstance(f, dict):
        return None
    code = safe_get(f, ["value_currency", "currency_code"])
    return str(code) if isinstance(code, str) else None


def extract_items(fields: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    items = fields.get("Items")
    if not isinstance(items, dict):
        return out

    arr = items.get("value_array")
    if not isinstance(arr, list):
        return out

    for entry in arr:
        if not isinstance(entry, dict):
            continue
        obj = entry.get("value_object")
        if not isinstance(obj, dict):
            continue

        desc_obj = obj.get("Description")
        desc = ""
        if isinstance(desc_obj, dict):
            desc = desc_obj.get("value_string") or desc_obj.get("content") or ""

        price_amt = safe_get(obj, ["TotalPrice", "value_currency", "amount"])
        price_code = safe_get(obj, ["TotalPrice", "value_currency", "currency_code"])

        out.append(
            {
                "description_original": desc,
                "total_amount": float(price_amt) if isinstance(price_amt, (int, float)) else None,
                "currency_code": price_code if isinstance(price_code, str) else None,
            }
        )
    return out


def extract_tax_details(fields: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    tax = fields.get("TaxDetails")
    if not isinstance(tax, dict):
        return out

    arr = tax.get("value_array")
    if not isinstance(arr, list):
        return out

    for entry in arr:
        if not isinstance(entry, dict):
            continue
        obj = entry.get("value_object")
        if not isinstance(obj, dict):
            continue

        desc_obj = obj.get("Description")
        desc = ""
        if isinstance(desc_obj, dict):
            desc = desc_obj.get("value_string") or desc_obj.get("content") or ""

        rate_obj = obj.get("Rate")
        rate = rate_obj.get("value_number") if isinstance(rate_obj, dict) else None

        amt = safe_get(obj, ["Amount", "value_currency", "amount"])
        code = safe_get(obj, ["Amount", "value_currency", "currency_code"])

        out.append(
            {
                "description_original": desc,
                "rate": float(rate) if isinstance(rate, (int, float)) else None,
                "amount": float(amt) if isinstance(amt, (int, float)) else None,
                "currency_code": code if isinstance(code, str) else None,
            }
        )
    return out


def build_curated_record(di_json: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    fields = get_doc_fields(di_json)
    if not fields:
        return {}, False

    merchant = get_string_field(fields, "MerchantName") or ""
    txn_date = get_date_field(fields, "TransactionDate")
    total_amt = get_currency_amount(fields, "Total")
    subtotal_amt = get_currency_amount(fields, "Subtotal")

    currency_code = (
        get_currency_code(fields, "Total")
        or get_currency_code(fields, "Subtotal")
        or None
    )

    curated = {
        "merchant_name_original": merchant,
        "transaction_date": txn_date,
        "currency_code": currency_code,
        "total_amount": total_amt,
        "subtotal_amount": subtotal_amt,
        "items": extract_items(fields),
        "tax_details": extract_tax_details(fields),
    }

    structured_used = bool(
        merchant.strip()
        or txn_date
        or total_amt is not None
        or curated["items"]
        or curated["tax_details"]
    )
    return curated, structured_used


def translate_curated_fields(curated: Dict[str, Any], to_lang: str) -> Dict[str, Any]:
    texts: List[str] = []
    refs: List[Tuple[str, Optional[int], str]] = []  # (section, index, target_field)

    texts.append(curated.get("merchant_name_original", ""))
    refs.append(("root", None, "merchant_name_translated"))

    items = curated.get("items") if isinstance(curated.get("items"), list) else []
    for i, it in enumerate(items):
        desc = it.get("description_original", "") if isinstance(it, dict) else ""
        texts.append(desc)
        refs.append(("items", i, "description_translated"))

    taxes = curated.get("tax_details") if isinstance(curated.get("tax_details"), list) else []
    for i, tx in enumerate(taxes):
        desc = tx.get("description_original", "") if isinstance(tx, dict) else ""
        texts.append(desc)
        refs.append(("tax_details", i, "description_translated"))

    translated = translate_texts(texts, to_lang=to_lang)

    out = json.loads(json.dumps(curated))
    for (section, idx, fieldname), t in zip(refs, translated):
        if section == "root":
            out[fieldname] = t
        else:
            out[section][idx][fieldname] = t

    return out


# ----------------------------
# Phase 3 helpers (3.1–3.3)
# ----------------------------
def _blob_exists(blob_client) -> bool:
    try:
        blob_client.get_blob_properties()
        return True
    except Exception:
        return False


def _sanitize_filename_piece(s: str, max_len: int = 80) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"[^a-z0-9\-_]+", "", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return (s[:max_len] or "unknown")


def _ensure_date_str(txn_date: Optional[str]) -> str:
    """
    DI often returns YYYY-MM-DD; keep that.
    Fallback to UTC date.
    """
    if isinstance(txn_date, str) and txn_date.strip():
        return txn_date.strip()
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _copy_then_delete(blob_service: BlobServiceClient, src_container: str, src_blob: str,
                      dst_container: str, dst_blob: str) -> None:
    src = blob_service.get_blob_client(container=src_container, blob=src_blob)
    dst = blob_service.get_blob_client(container=dst_container, blob=dst_blob)

    if not _blob_exists(src):
        logging.warning(f"Source blob missing, cannot move: {src_container}/{src_blob}")
        return

    # Start copy
    copy = dst.start_copy_from_url(src.url)

    # Poll copy status (simple)
    for _ in range(60):
        props = dst.get_blob_properties()
        status = props.copy.status  # type: ignore
        if status == "success":
            break
        if status == "failed":
            raise RuntimeError(f"Copy failed: {src_container}/{src_blob} -> {dst_container}/{dst_blob}")
        time.sleep(1)

    # Delete source after successful copy
    src.delete_blob()
    logging.info(f"Moved blob: {src_container}/{src_blob} -> {dst_container}/{dst_blob}")


# ----------------------------
# Registration entrypoints
# ----------------------------
def register_phase2(app: func.FunctionApp) -> None:
    """
    Your existing HTTP test endpoint (kept).
    """

    @app.function_name(name="phase2_translate_sample_receipt_v25")
    @app.route(route="phase2/translate-sample-v25", methods=["GET"])
    def phase2_translate_sample_receipt_v25(req: func.HttpRequest) -> func.HttpResponse:
        logging.info("Phase 2.5 translate-sample-v25 triggered")

        filename = req.params.get("file", "20251123_231142.jpg.receipt.json")
        sample_path = Path("sample_data") / filename

        if not sample_path.exists():
            return func.HttpResponse(f"Sample not found: {sample_path}", status_code=404)

        with sample_path.open("r", encoding="utf-8") as f:
            di_json: Dict[str, Any] = json.load(f)

        curated, structured_used = build_curated_record(di_json)

        if structured_used:
            curated_translated = translate_curated_fields(curated, to_lang=TRANSLATE_TO)
            out_doc = {
                "source_file": filename,
                "mode": "structured_then_fallback",
                "structured_used": True,
                "curated": curated_translated,
            }
        else:
            original_content = str(di_json.get("content", ""))
            if not original_content.strip():
                return func.HttpResponse("No 'content' found and no structured fields parsed.", status_code=400)

            out_doc = {
                "source_file": filename,
                "mode": "structured_then_fallback",
                "structured_used": False,
                "content_original": original_content,
                "content_translated": translate_long_text(original_content),
            }

        # If running locally, set os.environ to AZURITE_BLOB_CONNECTION_STRING. If deployed, set to AzureWebJobsStorage
        blob_service = BlobServiceClient.from_connection_string(os.environ["AZURITE_BLOB_CONNECTION_STRING"])
        out_name = filename.replace(".json", f".curated.translated.{TRANSLATE_TO}.json")

        blob_client = blob_service.get_blob_client(
            container=TRANSLATED_CONTAINER,
            blob=out_name,
        )
        blob_client.upload_blob(
            json.dumps(out_doc, ensure_ascii=False, indent=2).encode("utf-8"),
            overwrite=True,
            content_type="application/json",
        )

        return func.HttpResponse(
            f"Uploaded to {TRANSLATED_CONTAINER}/{out_name}",
            status_code=200,
        )


def register_phase3(app: func.FunctionApp) -> None:
    """
    Phase 3.1–3.3
    - Trigger on NEW DI outputs in output/*.receipt.json
    - Save translation JSON (translated/)
    - Save curated JSON (curated/)
    - Move+rename original receipt raw/ -> processed/date-merchant.ext
    """

    @app.function_name(name="phase3_translate_and_curate_from_output")
    @app.blob_trigger(
        arg_name="inblob",
        path=f"{OUTPUT_CONTAINER}/{{name}}",
        connection="AzureWebJobsStorage",
    )
    def phase3_translate_and_curate_from_output(inblob: func.InputStream):
        triggered_name = inblob.name  # e.g. "output/foo.jpg.receipt.json"
        just_blob = triggered_name.split("/", 1)[-1]  # "foo.jpg.receipt.json"

        # Only process DI receipt JSON outputs
        if not just_blob.endswith(".receipt.json"):
            logging.info(f"Skip non-receipt-json blob: {triggered_name}")
            return
    # If running locally, set os.environ to AZURITE_BLOB_CONNECTION_STRING. If deployed, set to AzureWebJobsStorage
        blob_service = BlobServiceClient.from_connection_string(os.environ["AZURITE_BLOB_CONNECTION_STRING"])

        # Deterministic output names (idempotency)
        base = just_blob[:-len(".receipt.json")]  # "foo.jpg"
        translated_blob_name = f"{base}.translated.{TRANSLATE_TO}.json"
        curated_blob_name = f"{base}.curated.translated.{TRANSLATE_TO}.json"

        curated_bc = blob_service.get_blob_client(container=CURATED_CONTAINER, blob=curated_blob_name)

        # Idempotency guard: if curated exists, assume done
        if _blob_exists(curated_bc):
            logging.info(f"Already processed (curated exists): {CURATED_CONTAINER}/{curated_blob_name}")
            return

        # Read DI JSON
        try:
            di_json = json.loads(inblob.read())
        except Exception as e:
            logging.exception(f"Failed to parse DI JSON for {triggered_name}: {e}")
            raise

        curated, structured_used = build_curated_record(di_json)

        if structured_used:
            curated_translated = translate_curated_fields(curated, to_lang=TRANSLATE_TO)
            out_curated_doc = {
                "source_di_blob": triggered_name,
                "mode": "structured_then_fallback",
                "structured_used": True,
                "curated": curated_translated,
            }
        else:
            original_content = str(di_json.get("content", ""))
            if not original_content.strip():
                logging.warning(f"No 'content' found and no structured fields parsed: {triggered_name}")
                out_curated_doc = {
                    "source_di_blob": triggered_name,
                    "mode": "structured_then_fallback",
                    "structured_used": False,
                    "error": "No content and no structured fields",
                }
            else:
                out_curated_doc = {
                    "source_di_blob": triggered_name,
                    "mode": "structured_then_fallback",
                    "structured_used": False,
                    "content_original": original_content,
                    "content_translated": translate_long_text(original_content),
                }

        # 3.2 Save translation step + curated step
        translated_doc = {
            "source_di_blob": triggered_name,
            "translated_at_utc": datetime.now(timezone.utc).isoformat(),
            "translate_to": TRANSLATE_TO,
            "payload": out_curated_doc,
        }

        translated_bc = blob_service.get_blob_client(container=TRANSLATED_CONTAINER, blob=translated_blob_name)
        translated_bc.upload_blob(
            json.dumps(translated_doc, ensure_ascii=False, indent=2).encode("utf-8"),
            overwrite=False,
            content_type="application/json",
        )

        curated_bc.upload_blob(
            json.dumps(out_curated_doc, ensure_ascii=False, indent=2).encode("utf-8"),
            overwrite=False,
            content_type="application/json",
        )

        logging.info(f"Wrote: {TRANSLATED_CONTAINER}/{translated_blob_name}")
        logging.info(f"Wrote: {CURATED_CONTAINER}/{curated_blob_name}")

        # 3.3 Move original raw receipt into processed/ with date-merchant filename
        # Derive original file name from DI output name: base was "foo.jpg"
        original_file = base  # includes extension (jpg/png/pdf/etc)
        raw_blob = original_file

        # Choose date + merchant for filename
        # Prefer translated merchant if present in structured path
        merchant = ""
        txn_date = None
        try:
            if structured_used and isinstance(out_curated_doc.get("curated"), dict):
                txn_date = out_curated_doc["curated"].get("transaction_date")
                merchant = out_curated_doc["curated"].get("merchant_name_translated") or out_curated_doc["curated"].get("merchant_name_original") or ""
        except Exception:
            pass

        date_str = _ensure_date_str(txn_date)
        merchant_piece = _sanitize_filename_piece(merchant)

        ext = ""
        if "." in original_file:
            ext = "." + original_file.rsplit(".", 1)[-1].lower()

        processed_name = f"{date_str}-{merchant_piece}{ext}"

        try:
            _copy_then_delete(
                blob_service,
                src_container=RAW_CONTAINER,
                src_blob=raw_blob,
                dst_container=PROCESSED_CONTAINER,
                dst_blob=processed_name,
            )
        except Exception as e:
            # Don’t fail the whole pipeline if move fails; you can re-run move manually
            logging.exception(f"Failed to move raw -> processed for {RAW_CONTAINER}/{raw_blob}: {e}")

        # Optional: also copy the DI JSON to doc-int-output (if you want a second archive beyond output/)
        # (You already do archival in function_app.py, so this is usually redundant.)
