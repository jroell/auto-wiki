import threading
import uuid
import time
import json
import os
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, Optional, Any, List, Set
import tempfile

from api.gcs_cache import gcs_copy, gcs_download, gcs_exists

try:
    from api.redis_store import RedisStore
except Exception:
    RedisStore = None  # type: ignore


JOB_STORE_PATH = Path.home() / ".adalflow" / "job_store.json"


class JobStatus:
    QUEUED = "queued"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"


class Job:
    def __init__(self, repo_url: str, repo_type: str, metadata: Dict[str, Any], task_name: str):
        self.id = str(uuid.uuid4())
        self.repo_url = repo_url
        self.repo_type = repo_type
        self.task_name = task_name
        self.status = JobStatus.QUEUED
        self.error: Optional[str] = None
        self.progress: Optional[str] = None
        self.created_at = time.time()
        self.updated_at = self.created_at
        self.attempts = 0
        self.metadata = metadata or {}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "repo_url": self.repo_url,
            "repo_type": self.repo_type,
            "task_name": self.task_name,
            "status": self.status,
            "error": self.error,
            "progress": self.progress,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "attempts": self.attempts,
            "metadata": self.metadata,
        }


class JobManager:
    def __init__(self, max_workers: int = 4, redis_url: Optional[str] = None):
        self.jobs: Dict[str, Job] = {}
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=max_workers)
        self.repo_locks: Dict[str, threading.Lock] = {}
        self.redis_store = None
        self.task_handlers: Dict[str, Callable[[Job], None]] = {}
        self._scheduled: Set[str] = set()
        self.gcs_bucket = os.getenv("JOB_STORE_GCS_BUCKET")
        self.gcs_object = os.getenv("JOB_STORE_GCS_OBJECT", "adalflow/jobs/job_store.json")
        if redis_url and RedisStore:
            try:
                self.redis_store = RedisStore(redis_url)
            except Exception:
                self.redis_store = None
        self._load_store()

    def _load_store(self):
        try:
            JOB_STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
            data = []
            if self.redis_store:
                data = self.redis_store.load()
            elif self.gcs_bucket and gcs_exists(self.gcs_bucket, self.gcs_object):
                tmp_file = Path(tempfile.gettempdir()) / f"job_store_{uuid.uuid4().hex}.json"
                gcs_download(self.gcs_bucket, self.gcs_object, str(tmp_file))
                data = json.loads(tmp_file.read_text())
                tmp_file.unlink(missing_ok=True)
            elif JOB_STORE_PATH.exists():
                data = json.loads(JOB_STORE_PATH.read_text())
            for item in data:
                job = Job(
                    repo_url=item.get("repo_url", ""),
                    repo_type=item.get("repo_type", ""),
                    metadata=item.get("metadata", {}),
                    task_name=item.get("task_name", "repo_ingest"),
                )
                job.id = item.get("id", job.id)
                job.status = item.get("status", JobStatus.QUEUED)
                job.error = item.get("error")
                job.progress = item.get("progress")
                job.created_at = item.get("created_at", time.time())
                job.updated_at = item.get("updated_at", job.created_at)
                job.attempts = item.get("attempts", 0)
                # If we crashed mid-run, mark for resume
                if job.status in (JobStatus.RUNNING, JobStatus.QUEUED):
                    job.status = JobStatus.QUEUED
                    job.progress = "rescheduled_after_restart"
                    job.metadata["_resume"] = True
                self.jobs[job.id] = job
        except Exception:
            # If load fails, start fresh without crashing
            self.jobs = {}

    def _persist(self):
        try:
            payload = [job.to_dict() for job in self.jobs.values()]
            if self.redis_store:
                self.redis_store.save(payload)
            else:
                JOB_STORE_PATH.write_text(json.dumps(payload))
                if self.gcs_bucket:
                    try:
                        gcs_copy(str(JOB_STORE_PATH), self.gcs_bucket, self.gcs_object)
                    except Exception:
                        # Ignore persistence errors to avoid breaking runtime
                        pass
        except Exception:
            # Ignore persistence errors to avoid breaking runtime
            pass

    def _get_repo_lock(self, repo_url: str) -> threading.Lock:
        with self.lock:
            if repo_url not in self.repo_locks:
                self.repo_locks[repo_url] = threading.Lock()
            return self.repo_locks[repo_url]

    def register_task(self, task_name: str, handler: Callable[[Job], None]):
        self.task_handlers[task_name] = handler

    def _schedule(self, job: Job):
        # Prevent duplicate submissions within a process
        if job.id in self._scheduled:
            return
        handler = self.task_handlers.get(job.task_name)
        if not handler:
            raise ValueError(f"No handler registered for task {job.task_name}")
        self._scheduled.add(job.id)

        def _run():
            repo_lock = self._get_repo_lock(job.repo_url)
            with repo_lock:
                self._update(job.id, status=JobStatus.RUNNING, progress="starting", attempts=job.attempts + 1)
                try:
                    handler(job)
                    self._update(job.id, status=JobStatus.SUCCESS, progress="done", error=None)
                except Exception as e:
                    self._update(job.id, status=JobStatus.FAILED, error=str(e), progress="error")

        self.executor.submit(_run)

    def create_job(self, repo_url: str, repo_type: str, metadata: Dict[str, Any], task_name: str) -> Job:
        job = Job(repo_url=repo_url, repo_type=repo_type, metadata=metadata, task_name=task_name)
        with self.lock:
            self.jobs[job.id] = job
            self._persist()
        self._schedule(job)
        return job

    def _update(self, job_id: str, **kwargs):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                return
            for k, v in kwargs.items():
                if hasattr(job, k):
                    setattr(job, k, v)
            job.updated_at = time.time()
            self._persist()

    def update_job(self, job_id: str, **kwargs):
        self._update(job_id, **kwargs)

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self.lock:
            return [job.to_dict() for job in self.jobs.values()]

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            job = self.jobs.get(job_id)
            return job.to_dict() if job else None

    def retry_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                return None
            job.status = JobStatus.QUEUED
            job.progress = "retrying"
            job.error = None
            job.updated_at = time.time()
            job.metadata.pop("_resume", None)
            self._persist()
        self._schedule(job)
        return job.to_dict()

    def resume_incomplete_jobs(self):
        """
        Re-schedule jobs that were in-flight when the process was interrupted.
        """
        with self.lock:
            resumable = [job for job in self.jobs.values() if job.metadata.get("_resume")]
        for job in resumable:
            # Remove resume marker so we don't loop forever
            with self.lock:
                job.metadata.pop("_resume", None)
                self._persist()
            self._schedule(job)


# Singleton job manager for the API module to import
_workers_env = os.getenv("MAX_JOB_WORKERS")
_redis_url = os.getenv("REDIS_URL")
try:
    _workers_int = int(_workers_env) if _workers_env else None
except Exception:
    _workers_int = None

default_workers = _workers_int or min(8, (os.cpu_count() or 4) * 2)
job_manager = JobManager(max_workers=default_workers, redis_url=_redis_url)
