# ============================
# function_app.py (DROP-IN)
# ============================
import json
import logging
import os
from datetime import datetime, timezone

import azure.functions as func
from azure.storage.blob import BlobServiceClient
from azure.ai.documentintelligence import DocumentIntelligenceClient
from azure.core.credentials import AzureKeyCredential
from azure.core.serialization import as_attribute_dict

app = func.FunctionApp()

# App settings
DOC_INTEL_ENDPOINT = os.environ["DOCUMENT_INTELLIGENCE_ENDPOINT"]
DOC_INTEL_KEY = os.environ["DOCUMENT_INTELLIGENCE_KEY"]

RAW_CONTAINER = os.environ.get("RAW_CONTAINER", "raw")
OUTPUT_CONTAINER = os.environ.get("OUTPUT_CONTAINER", "output")
DOC_INT_OUTPUT_CONTAINER = os.environ.get("DOC_INT_OUTPUT_CONTAINER", "doc-int-output")

doc_client = DocumentIntelligenceClient(
    endpoint=DOC_INTEL_ENDPOINT,
    credential=AzureKeyCredential(DOC_INTEL_KEY),
)


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _make_unique_blob_name(blob_service: BlobServiceClient, container: str, blob: str) -> str:
    """
    If blob already exists, append a UTC timestamp before the extension to avoid overwrites.
    """
    bc = blob_service.get_blob_client(container=container, blob=blob)
    try:
        bc.get_blob_properties()
        # Exists -> make unique
        if "." in blob:
            base, ext = blob.rsplit(".", 1)
            return f"{base}.{_utc_stamp()}.{ext}"
        return f"{blob}.{_utc_stamp()}"
    except Exception:
        # Does not exist
        return blob


@app.blob_trigger(
    arg_name="inblob",
    path="raw/{name}",
    connection="AzureWebJobsStorage",
)
def receipt_extract_to_json(inblob: func.InputStream):
    """
    Trigger: raw/{name}
    Action: Document Intelligence (prebuilt-receipt)
    Outputs:
      - output/{original_filename}.receipt.json  (event/output)
      - doc-int-output/{same_name}.receipt.json  (archival copy)
    """
    blob_name = inblob.name  # e.g., "raw/foo.jpg"
    logging.info(f"Triggered by blob: {blob_name}, Size: {inblob.length} bytes")

    receipt_bytes = inblob.read()

    poller = doc_client.begin_analyze_document(
        model_id="prebuilt-receipt",
        body=receipt_bytes,
    )
    result = poller.result()
    result_dict = as_attribute_dict(result)

    original_file = blob_name.split("/")[-1]  # "foo.jpg"
    out_name = f"{original_file}.receipt.json"

    
    # If running locally, set os.environ to AZURITE_BLOB_CONNECTION_STRING. If deployed, set to AzureWebJobsStorage
    blob_service = BlobServiceClient.from_connection_string(os.environ["AZURITE_BLOB_CONNECTION_STRING"]) # Change to 

    # Avoid overwriting existing output blobs (prevents “update” re-triggers)
    out_name_unique = _make_unique_blob_name(blob_service, OUTPUT_CONTAINER, out_name)

    payload = json.dumps(result_dict, ensure_ascii=False, indent=2).encode("utf-8")

    # 1) Write to output/
    out_blob = blob_service.get_blob_client(container=OUTPUT_CONTAINER, blob=out_name_unique)
    out_blob.upload_blob(payload, overwrite=False, content_type="application/json")
    logging.info(f"Wrote DI JSON to: {OUTPUT_CONTAINER}/{out_name_unique}")

    # 2) Archive copy to doc-int-output/
    arch_blob = blob_service.get_blob_client(container=DOC_INT_OUTPUT_CONTAINER, blob=out_name_unique)
    arch_blob.upload_blob(payload, overwrite=False, content_type="application/json")
    logging.info(f"Archived DI JSON to: {DOC_INT_OUTPUT_CONTAINER}/{out_name_unique}")


from translate_receipt_function import register_phase2, register_phase3

register_phase2(app)   # keep your HTTP test route
register_phase3(app)   # phase 3.1–3.3 pipeline
