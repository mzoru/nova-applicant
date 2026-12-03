# 📜 Contrat d'interface — v1

> Source de vérité partagée par l'API, le worker, la plateforme et la CI.
> Toute modification ultérieure passe par une PR relue par les rôles concernés.
>
> Validé par : API ☐ · Worker ☐ · Plateforme ☐ · CI & Ops ☐
>
> Les valeurs marquées *(tests)* sont imposées par les tests fournis (`api/tests`, `worker/tests`) ;
> les autres sont des propositions à valider.

## Ressources AWS (Floci)

| Élément | Valeur |
|---|---|
| Endpoint (dans le réseau Docker) | `http://floci:4566` |
| Région | `us-east-1` |
| Bucket S3 | `uploads` *(tests)* |
| Queue SQS | `jobs` *(tests)* |
| Dead-letter queue | `jobs-dlq`, `maxReceiveCount=3` |
| Table DynamoDB | `results`, clé de partition `job_id` (type S), `PAY_PER_REQUEST` *(tests)* |
| Clé S3 d'un fichier | `<job_id>/<filename>`, `filename` passé par `secure_filename` (défaut `fichier`) *(tests)* |

## Message SQS (JSON, publié par l'API)

```json
{
  "job_id": "3f6c1e2a-8b4d-4c1e-9a7f-2d5e8b1c0a94",
  "bucket": "uploads",
  "key": "3f6c1e2a-8b4d-4c1e-9a7f-2d5e8b1c0a94/rapport.txt",
  "filename": "rapport.txt",
  "submitted_at": "2026-12-03T10:15:00.123456+00:00"
}
```

- `job_id` : UUID v4 (36 caractères) *(tests)*
- `bucket`, `key`, `submitted_at` (ISO 8601 UTC) *(tests)*
- `filename` : ajouté pour que le worker n'ait pas à le déduire de `key` (il peut aussi prendre la partie après `/`)

## Item DynamoDB (`results`)

| Attribut | Type | Écrit par | Remarque |
|---|---|---|---|
| `job_id` | S | API | clé de partition |
| `status` | S | API puis worker | `PENDING` (API) → `DONE` ou `FAILED` (worker) *(tests)* |
| `filename` | S | API et worker | nom du fichier déposé *(tests)* |
| `submitted_at` | S | API | ISO 8601 UTC |
| `lines` | N | worker | si `DONE` *(tests)* |
| `words` | N | worker | si `DONE` *(tests)* |
| `bytes` | N | worker | si `DONE` *(tests)* |
| `sha256` | S | worker | empreinte hexadécimale, si `DONE` |
| `processed_at` | S | worker | ISO 8601 UTC, si `DONE` ou `FAILED` |
| `error` | S | worker | si `FAILED`, ex. `fichier introuvable : <key>` *(tests : contient « introuvable »)* |

Le worker **réécrit l'item complet** (`put_item`) : il recopie `submitted_at` si le message le contient.

## API HTTP (port 8000)

| Route | Requête | Réponses |
|---|---|---|
| `POST /upload` | `multipart/form-data`, champ `file` (≤ 10 Mo) | `202 {"job_id": "…"}` · `400 {"error": …}` si `file` absent · `413` si > 10 Mo |
| `GET /status/<job_id>` | — | `200` avec l'item DynamoDB (nombres en entiers) · `404 {"error": …}` si inconnu |
| `GET /healthz` | — | `200 {"status": "ok", "version": "<APP_VERSION>"}` · `503 {"status": "error"}` si Floci/bucket injoignable |
| `GET /metrics` | — | `200`, format texte Prometheus |

Ordre dans `POST /upload` : **S3 → DynamoDB `PENDING` → SQS**, puis `202`.
(Le worker ne reçoit jamais un message dont le fichier ou l'item n'existe pas encore.)

## Gestion des erreurs du worker

| Cas | Décision |
|---|---|
| Succès | item `DONE` complet, `delete_message`, `jobs_processed_total` +1 |
| Fichier S3 absent | item `FAILED` + `error`, `delete_message`, `jobs_failed_total` +1 (pas de retry) |
| Message illisible (JSON invalide…) | `change_message_visibility(VisibilityTimeout=0)`, `jobs_failed_total` +1 ; après 3 réceptions → `jobs-dlq` |

Le worker ne plante **jamais** à cause d'un message ; arrêt propre sur `SIGTERM` (< 15 s).

## Métriques Prometheus

| Service | Port | Métriques |
|---|---|---|
| API | `8000` (`/metrics`) | `uploads_total`, `http_requests_total{route,code}`, `upload_bytes` (histogramme, 100 o → 10 Mo) |
| Worker | `9100` (`/metrics`) | `jobs_processed_total`, `jobs_failed_total`, `job_processing_seconds` (histogramme) |

## Configuration commune

| Variable | Défaut |
|---|---|
| `AWS_ENDPOINT_URL` | `http://floci:4566` |
| `AWS_DEFAULT_REGION` | `us-east-1` |
| `BUCKET_NAME` | `uploads` |
| `QUEUE_NAME` | `jobs` (DLQ : `${QUEUE_NAME}-dlq`) |
| `TABLE_NAME` | `results` |
| `APP_VERSION` | `1.0.0` (build arg de l'API) |
| `METRICS_PORT` | `9100` (worker) |
| `SECRETS_DIR` | `/run/secrets` |

**Secrets** : Docker secrets `aws_access_key_id` et `aws_secret_access_key`, lus dans `/run/secrets/<nom>`
(mode Swarm). S'ils sont absents (mode compose), repli sur les variables `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`.
Aucun identifiant dans les images, le code ou les logs.
