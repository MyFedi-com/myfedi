"""The task that deletes files from the S3 bucket. On its own, as the models queue it and the other tasks import them.
"""
import boto3
from flask import current_app

from app.extensions import celery


# The name it always had: a task queued before an update is run after it.
@celery.task(name='app.shared.tasks.maintenance.delete_from_s3')
def delete_from_s3(s3_files_to_delete):
    """Celery task: delete the objects with these keys from the bucket, in one request. Keys it could not delete are not
    reported."""
    delete_payload = {
        'Objects': [{'Key': key} for key in s3_files_to_delete],
        'Quiet': True
    }
    boto3_session = boto3.session.Session()
    s3 = boto3_session.client(
        service_name='s3',
        region_name=current_app.config['S3_REGION'],
        endpoint_url=current_app.config['S3_ENDPOINT'],
        aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
        aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
    )
    try:
        s3.delete_objects(Bucket=current_app.config['S3_BUCKET'], Delete=delete_payload)
    finally:
        s3.close()
