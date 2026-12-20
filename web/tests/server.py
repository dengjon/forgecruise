"""Serve the production UI against an ephemeral simulation for browser tests."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn

from planferry.api.app import create_app
from planferry.api.auth import enroll
from planferry.models import Actor, Clause, PlanDraft
from planferry.runtime import build_local_engine

with TemporaryDirectory() as directory:
    engine = build_local_engine(Path(directory), initialize=True)
    engine.create_project(
        project_id="demo",
        name="缓存服务",
        repo_path=directory,
        solo_mode_allowed=False,
    )
    for actor, role in (("alice", "engineer"), ("bob", "admin")):
        enroll(
            engine,
            actor,
            actor + "@example.invalid",
            role,
            token=os.environ["PF_TEST_" + actor.upper()],
        )
    engine.create_plan(
        project_id="demo",
        plan_id="cache",
        actor=Actor(actor_id="alice"),
        draft=PlanDraft(
            title="缓存失效策略",
            summary="减少过期缓存命中",
            designated_acceptor="bob",
            clauses=[Clause(clause_id="C1", title="过期后回源", examples=["TTL = 0"])],
        ),
    )
    uvicorn.run(create_app(engine), host="127.0.0.1", port=17937, log_level="warning")
