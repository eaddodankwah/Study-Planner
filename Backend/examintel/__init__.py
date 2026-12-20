"""EXAMINTEL — the Agents section of Study Planner.

A set of specialist agents (document analyst, examination analyst, forecaster,
question generator, examiner and revision planner) sharing one course-scoped
evidence store. Register from app.py with get_blueprints()/ensure_worker().
"""

from . import analysis, config, repository, services

__all__ = [
    "analysis", "config", "repository", "services",
    "get_blueprints", "ensure_worker", "init_tables",
]


def init_tables():
    repository.init_tables()


def get_blueprints():
    from .routes_pages import examintel_pages
    from .routes_api import examintel_api

    return [examintel_pages, examintel_api]


def ensure_worker():
    from .worker import ensure_worker as _ensure_worker

    return _ensure_worker()
