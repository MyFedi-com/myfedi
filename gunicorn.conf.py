import multiprocessing
import os

cpu_cores = multiprocessing.cpu_count()

if num_workers := os.environ.get('GUNICORN_WORKERS'):
    workers = int(num_workers)
else:
    workers = max(4, cpu_cores // 2)
threads = 2

worker_tmp_dir = '/dev/shm'

bind = '0.0.0.0:5000'
umask = 0o007
reload = False

worker_class = 'gthread'


def access_log_enabled(value):
    """Whether ACCESS_LOG asks for gunicorn's access log. It is off unless the value is a plain yes (1, true, yes, on),
    so a typo never starts logging visitors."""
    return (value or '').strip().lower() in ('1', 'true', 'yes', 'on')


#logging
accesslog = '-' if access_log_enabled(os.environ.get('ACCESS_LOG')) else None
errorlog = '-'

if gunicorn_max_requests := os.environ.get('GUNICORN_MAX_REQUESTS'):
    max_requests = int(gunicorn_max_requests)
else:
    max_requests = 2000

max_requests_jitter = 50

keepalive = 20
