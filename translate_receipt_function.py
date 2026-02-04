import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import azure.functions as func
import requests
from azure.storage.blob import BlobServiceClient


TRANSLATOR_ENDPOINT = os.environ.get(
    "TRANSLATOR_ENDPOINT", "https://api.cognitive.microsofttranslator.com/"
)
TRANSLATOR_KEY = os.environ["TRANSLATOR_KEY"]
TRANSLATOR_REGION = os.environ["TRANSLATOR_REGION"]
TRANSLATE_TO = os.environ.get("TRANSLATE_TO", "en")
TRANSLATED_CONTAINER = os.environ.get("TRANSLATED_CONTAINER", "translated")


def translate_texts(texts: List[str], to_lang: str = "en", from_lang: Optional[str] = None) -> List[str]:
    url = f"{TRANSLATOR_ENDPOINT.rstrip('/')}/translate"
    params = {"api-version": "3.0", "to": to_lang}
    if from_lang:
        params["from"] = from_lang

    headers = {
        "Ocp-Apim-Subscription-Key": TRANSLATOR_KEY,
        "Ocp-Apim-Subscription-Region": TRANSLATOR_REGION,
        "Content-Type": "application/json",
    }
    body = [{"text": t or ""} for t in texts]

    resp = requests.post(url, params=params, headers=headers, json=body, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    out = []
    for item in data:
        translations = item.get("translations") or []
        out.append(translations[0].get("text", "") if translations else "")
    return out


def chunk_text(text: str, max_chars: int = 4000) -> List[str]:
    if not text:
        return [""]

    chunks, buf, buf_len = [], [], 0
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


def register_phase2(app: func.FunctionApp) -> None:
    """
    Register Phase 2 functions on the provided FunctionApp instance.
    Prevents circular imports by keeping app creation in function_app.py only.
    """

    @app.function_name(name="phase2_translate_sample_receipt")
    @app.route(route="phase2/translate-sample", methods=["GET"])
    def phase2_translate_sample_receipt(req: func.HttpRequest) -> func.HttpResponse:
        logging.info("Phase 2 translate-sample triggered")

        
        filename = req.params.get("file", "20251123_231142.jpg.receipt.json")
        sample_path = Path("sample_data") / filename

        if not sample_path.exists():
            return func.HttpResponse(f"Sample not found: {sample_path}", status_code=404)

        with sample_path.open("r", encoding="utf-8") as f:
            doc: Dict[str, Any] = json.load(f)

        original_content = str(doc.get("content", ""))
        if not original_content.strip():
            return func.HttpResponse("No 'content' field found to translate.", status_code=400)

        translated_content = translate_long_text(original_content)

        out_doc = {
            "source_file": filename,
            "model_id": doc.get("model_id"),
            "content_original": original_content,
            "content_translated": translated_content,
        }

        blob_service = BlobServiceClient.from_connection_string(os.environ["AZURITE_BLOB_CONNECTION_STRING"])
        out_name = filename.replace(".json", f".translated.{TRANSLATE_TO}.json")
        blob_client = blob_service.get_blob_client(container=TRANSLATED_CONTAINER, blob=out_name)

        blob_client.upload_blob(
            json.dumps(out_doc, ensure_ascii=False, indent=2).encode("utf-8"),
            overwrite=True,
            content_type="application/json",
        )

        return func.HttpResponse(f"Uploaded to {TRANSLATED_CONTAINER}/{out_name}", status_code=200)
