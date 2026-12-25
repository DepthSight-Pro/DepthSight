from contextvars import ContextVar


cloud_task_id = ContextVar("cloud_task_id", default=None)
