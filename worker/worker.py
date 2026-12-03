"""Worker du pipeline : consomme la queue SQS, analyse le fichier S3, écrit le résultat dans DynamoDB.

Contrat : voir docs/CONTRAT.md (source de vérité partagée avec l'API).
"""

import hashlib
import json
import logging
import os
import signal
import time
from datetime import UTC, datetime

import boto3
from botocore.config import Config
from prometheus_client import Counter, Histogram, start_http_server

BUCKET_NAME = os.environ.get("BUCKET_NAME", "uploads")
QUEUE_NAME = os.environ.get("QUEUE_NAME", "jobs")
TABLE_NAME = os.environ.get("TABLE_NAME", "results")
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9100"))
SECRETS_DIR = os.environ.get("SECRETS_DIR", "/run/secrets")

logging.basicConfig(level=logging.INFO, format="%(asctime)s worker %(levelname)s %(message)s")
log = logging.getLogger("worker")

log = logging.getLogger(__name__)

JOBS_PROCESSED = Counter(
    "jobs_processed_total",
    "Jobs traités avec succès"
)

JOBS_FAILED = Counter(
    "jobs_failed_total",
    "Jobs en échec"
)

PROCESSING_SECONDS = Histogram(
    "job_processing_seconds",
    "Durée de traitement des jobs en secondes"
)

class PermanentError(Exception):
    """Erreur définitive (fichier absent...) : inutile de réessayer le message."""


running = True


def stop(signum, _frame):
    """SIGTERM (docker stop, rolling update) : on finit le message en cours puis on sort."""
    global running
    log.info("signal %s reçu, arrêt après le message en cours", signum)
    running = False


def read_secret(name, env_var):
    """Lit un Docker secret (/run/secrets/<name>), sinon la variable d'environnement."""
    try:
        with open(os.path.join(SECRETS_DIR, name), encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return os.environ.get(env_var)


def aws(service, kind="client"):
    """Crée un client (ou une ressource) boto3 pointant vers Floci."""
    factory = boto3.client if kind == "client" else boto3.resource
    return factory(
        service,
        endpoint_url=os.environ.get("AWS_ENDPOINT_URL"),
        region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        aws_access_key_id=read_secret("aws_access_key_id", "AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=read_secret("aws_secret_access_key", "AWS_SECRET_ACCESS_KEY"),
        config=Config(connect_timeout=2, read_timeout=15, retries={"max_attempts": 2}),
    )


def compute_stats(data):
    texte = data.decode("utf-8", errors="replace")

    lines = len(texte.splitlines())
    words = len(texte.split())
    size = len(data)
    sha256 = hashlib.sha256(data).hexdigest()

    return {
        "lines": lines,
        "words": words,
        "bytes": size,
        "sha256": sha256,
    }

def process(body, s3, table):
    msg = json.loads(body)

    job_id = msg["job_id"]
    bucket = msg["bucket"]
    key = msg["key"]

    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
        data = obj["Body"].read()
    except s3.exceptions.NoSuchKey:
        raise PermanentError(
            f"fichier introuvable : s3://{bucket}/{key}"
        )

    stats = compute_stats(data)

    table.put_item(
        Item={
            "job_id": job_id,
            "status": "DONE",
            "filename": key.rsplit("/", 1)[-1],
            "processed_at": datetime.now(UTC).isoformat(),
            **stats,
        }
    )
    """Traite un message SQS. Lève PermanentError si le job ne pourra jamais réussir."""

def handle(message, sqs, queue_url, s3, table):
    receipt = message["ReceiptHandle"]
    body = message["Body"]

    start = time.monotonic()

    try:
        # Traiter le message
        process(body, s3, table)

        # Succès : supprimer le message de la file SQS
        sqs.delete_message(
            QueueUrl=queue_url,
            ReceiptHandle=receipt
        )

        JOBS_PROCESSED.inc()

    except PermanentError as exc:
        # Erreur définitive : enregistrer le job en échec
        job_id = json.loads(body)["job_id"]

        table.put_item(
            Item={
                "job_id": job_id,
                "status": "FAILED",
                "error": str(exc),
                "processed_at": datetime.now(UTC).isoformat()
            }
        )

        # Supprimer le message puisqu'il ne doit pas être réessayé
        sqs.delete_message(
            QueueUrl=queue_url,
            ReceiptHandle=receipt
        )

        JOBS_FAILED.inc()

    except Exception as exc:  # noqa: BLE001
        # Erreur temporaire ou inattendue : conserver le message
        log.exception("Erreur pendant le traitement du message : %s", exc)

        # Rendre le message immédiatement disponible pour un nouvel essai
        sqs.change_message_visibility(
            QueueUrl=queue_url,
            ReceiptHandle=receipt,
            VisibilityTimeout=0
        )

        JOBS_FAILED.inc()

    finally:
        # Enregistrer la durée totale du traitement
        PROCESSING_SECONDS.observe(time.monotonic() - start)
    """Traite un message et décide de son sort : supprimé, FAILED, ou retenté (→ DLQ)."""

def get_queue_url(sqs):
    """Attend que la queue existe (l'init infra peut être en retard au démarrage)."""
    while running:
        try:
            return sqs.get_queue_url(QueueName=QUEUE_NAME)["QueueUrl"]
        except Exception as exc:  # noqa: BLE001
            log.warning("queue %s indisponible (%s), nouvel essai dans 2 s", QUEUE_NAME, exc)
            time.sleep(2)
    return None


def main():
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    start_http_server(METRICS_PORT)
    sqs, s3 = aws("sqs"), aws("s3")
    table = aws("dynamodb", "resource").Table(TABLE_NAME)
    queue_url = get_queue_url(sqs)
    log.info("en écoute sur %s, métriques sur :%d", queue_url, METRICS_PORT)
    while running:
        try:
            response = sqs.receive_message(
                QueueUrl=queue_url,
                WaitTimeSeconds=10,
                MaxNumberOfMessages=5
            )

        except Exception as exc:  # noqa: BLE001
            log.warning(
                "Erreur lors de la récupération des messages SQS : %s",
                exc
            )
            time.sleep(2)
            continue

        for message in response.get("Messages", []):
            handle(message, sqs, queue_url, s3, table)
    log.info("arrêt propre")


if __name__ == "__main__":
    main()
