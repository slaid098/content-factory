from __future__ import annotations

import ast
import importlib
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from content_factory.constants import (
    ARCHIVE_DIR,
    BUFFER_DIR,
    CONFIG_DIR,
    CONTENT_DIR,
    DB_DIR,
    GENERATED_DIR,
    INCIDENTS_DIR,
    PREVIEW_DIR,
    PROFILES_DIR,
    QUERIES_DIR,
    SOURCES_DIR,
    SUPPLIERS_DIR,
    UNIQUE_DIR,
)

_ROOT = Path(__file__).resolve().parents[3]
_WORKFLOW = Path(".github/workflows/ci.yml")
_DEPLOY_SCRIPT = Path("scripts/deploy.sh")
_DEPLOY_README = Path("deploy/README.md")
_PROD_DOCKERFILE = Path("docker/prod/Dockerfile")
_PATHS_CONSTANTS = Path("src/content_factory/constants/paths.py")
_SECRETS = (
    "DEPLOY_HOST",
    "DEPLOY_PORT",
    "DEPLOY_USER",
    "DEPLOY_SSH_KEY",
    "DEPLOY_KNOWN_HOSTS",
)

# Каталоги app_data, которые обязан готовить init: список и порядок повторяют
# _ensure_directories из config/settings.py. content лежит в пути chroot и
# остаётся root:root 0755, остальные каталоги отдаются app (10001:10001 0750).
_APP_DATA_DIRS = (
    CONFIG_DIR,
    DB_DIR,
    CONTENT_DIR,
    ARCHIVE_DIR,
    QUERIES_DIR,
    GENERATED_DIR,
    PREVIEW_DIR,
    INCIDENTS_DIR,
    SUPPLIERS_DIR,
)
_WRITABLE_APP_DATA_DIRS = tuple(name for name in _APP_DATA_DIRS if name != CONTENT_DIR)
# Рабочие каталоги движка уникализации: не из constants, но init их готовит.
_EXTRA_WRITABLE_DIRS = ("uniq", "uniq-shadow")
# *_DIR из constants/paths.py вне app_data: init их не создаёт.
_NON_APP_DATA_DIRS = frozenset({PROFILES_DIR, SOURCES_DIR, UNIQUE_DIR, BUFFER_DIR})


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((_ROOT / name).read_text(encoding="utf-8"))


def _deploy_script() -> str:
    return (_ROOT / _DEPLOY_SCRIPT).read_text(encoding="utf-8")


def _workflow() -> dict[str, Any]:
    workflow = _load(str(_WORKFLOW))
    # PyYAML по правилам YAML 1.1 читает ключ `on` как boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    return {**workflow, "on": triggers}


def _build_push_step() -> dict[str, Any]:
    steps = _workflow()["jobs"]["build-push"]["steps"]
    return next(step for step in steps if step.get("uses") == "docker/build-push-action@v6")


def test_compose_contract() -> None:
    services = _load("compose.yaml")["services"]

    api = services["api"]
    worker = services["worker"]

    assert api["image"] == "ghcr.io/slaid098/content-factory:${IMAGE_TAG:-latest}"
    assert api["build"] == {"context": ".", "dockerfile": _PROD_DOCKERFILE.as_posix()}
    assert api["command"] == ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
    assert api["ports"] == ["127.0.0.1:8000:8000"]
    assert api["healthcheck"]["test"] == [
        "CMD",
        "curl",
        "-f",
        "http://127.0.0.1:8000/api/v1/stock",
    ]
    assert api["restart"] == "unless-stopped"
    assert worker["command"] == [
        "python",
        "scripts/prefect_worker.py",
        "--pool",
        "content-factory",
        "--limit",
        "2",
    ]
    assert worker["restart"] == "unless-stopped"
    assert "./app_data:/app/app_data" in api["volumes"]
    assert "./app_data:/app/app_data" in worker["volumes"]


def test_docker_layout_contract() -> None:
    services = _load("compose.yaml")["services"]
    build = _build_push_step()["with"]

    assert not (_ROOT / "Dockerfile").exists()
    assert (_ROOT / _PROD_DOCKERFILE).is_file()
    assert build["context"] == "."
    assert build["file"] == _PROD_DOCKERFILE.as_posix()
    assert {service["build"]["dockerfile"] for service in services.values()} == {
        _PROD_DOCKERFILE.as_posix()
    }


def test_worker_command_caps_concurrent_flow_runs() -> None:
    command = _load("compose.yaml")["services"]["worker"]["command"]

    assert command.count("--limit") == 1
    limit = command.index("--limit")
    assert command[limit + 1] == "2"


def test_compose_delivery_contract() -> None:
    compose = _load("compose.yaml")
    services = compose["services"]
    api = services["api"]

    assert "/app/app_data/archive" in services["init"]["command"][0]
    assert api["environment"]["CONTENT_FACTORY_DELIVERY_TOKEN"] == (
        "${CONTENT_FACTORY_DELIVERY_TOKEN:-}"
    )
    assert api["environment"]["CONTENT_FACTORY_DELIVERY_RETENTION_HOURS"] == (
        "${CONTENT_FACTORY_DELIVERY_RETENTION_HOURS:-24}"
    )
    assert compose["networks"]["content-bus"]["internal"] is True
    assert api["networks"]["content-bus"]["aliases"] == ["content-factory-api"]
    assert api["ports"] == ["127.0.0.1:8000:8000"]


def test_compose_incidents_directory_contract() -> None:
    init = _load("compose.yaml")["services"]["init"]
    lines = [line.strip() for line in init["command"][0].splitlines()]
    mkdir = next(line for line in lines if line.startswith("mkdir -p /app/app_data/config"))
    chown = next(line for line in lines if line.startswith("chown -R 10001:10001"))
    chmod = next(line for line in lines if line.startswith("chmod -R 0750"))

    assert "/app/app_data/incidents" in mkdir
    assert "/app/app_data/incidents" in chown
    assert "/app/app_data/incidents" in chmod


def test_compose_uniq_directories_contract() -> None:
    init = _load("compose.yaml")["services"]["init"]
    lines = [line.strip() for line in init["command"][0].splitlines()]
    mkdir = next(line for line in lines if line.startswith("mkdir -p /app/app_data/config"))
    chown = next(line for line in lines if line.startswith("chown -R 10001:10001"))
    chmod = next(line for line in lines if line.startswith("chmod -R 0750"))

    for directory in ("/app/app_data/uniq", "/app/app_data/uniq-shadow"):
        assert directory in mkdir
        assert directory in chown
        assert directory in chmod


def _init_command_lines() -> list[str]:
    init = _load("compose.yaml")["services"]["init"]
    return [line.strip() for line in init["command"][0].splitlines() if line.strip()]


def _init_paths(prefix: str, skip: int) -> list[str]:
    line = next((line for line in _init_command_lines() if line.startswith(prefix)), None)
    assert line is not None, f"init не выполняет шаг {prefix!r}"
    return line.split()[skip:]


def _declared_dir_constants() -> dict[str, str]:
    tree = ast.parse((_ROOT / _PATHS_CONSTANTS).read_text(encoding="utf-8"))
    declared: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or not target.id.endswith("_DIR"):
            continue
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            declared[target.id] = node.value.value
    return declared


def test_init_creates_every_app_data_directory() -> None:
    writable = [*_WRITABLE_APP_DATA_DIRS, *_EXTRA_WRITABLE_DIRS]
    mkdir = _init_paths("mkdir -p ", 2)
    chown = _init_paths("chown -R 10001:10001 ", 3)
    chmod = _init_paths("chmod -R 0750 ", 3)

    for directory in writable:
        path = f"/app/app_data/{directory}"
        assert path in mkdir, f"init не создаёт {path}"
        assert path in chown, f"init не выставляет 10001:10001 на {path}"
        assert path in chmod, f"init не выставляет 0750 на {path}"

    suppliers = f"/app/app_data/{SUPPLIERS_DIR}"
    assert suppliers in mkdir
    assert suppliers in chown
    assert suppliers in chmod


def test_init_keeps_app_data_and_content_root_owned() -> None:
    lines = _init_command_lines()
    content = f"/app/app_data/{CONTENT_DIR}"

    assert f"mkdir -p {content}" in lines
    assert f"chown root:root /app/app_data {content}" in lines
    assert f"chmod 0755 /app/app_data {content}" in lines


def test_init_recursive_changes_stay_in_writable_directories() -> None:
    allowed = {
        f"/app/app_data/{name}" for name in (*_WRITABLE_APP_DATA_DIRS, *_EXTRA_WRITABLE_DIRS)
    }
    content = f"/app/app_data/{CONTENT_DIR}"
    recursive = [
        line for line in _init_command_lines() if line.startswith(("chown -R", "chmod -R"))
    ]

    assert recursive
    for line in recursive:
        paths = line.split()[3:]
        assert paths
        assert set(paths) <= allowed, f"{line} затрагивает каталоги вне allowlist"
        assert "/app/app_data" not in paths
        assert content not in paths


def test_init_directories_match_paths_constants() -> None:
    declared = _declared_dir_constants()
    known = {*_APP_DATA_DIRS, *_NON_APP_DATA_DIRS}
    unknown = set(declared.values()) - known

    assert not unknown, (
        f"каталоги {sorted(unknown)} объявлены в constants/paths.py, но не "
        "классифицированы: добавьте их в init compose.yaml и _APP_DATA_DIRS "
        "или в _NON_APP_DATA_DIRS"
    )


def test_compose_services_start_after_init() -> None:
    services = _load("compose.yaml")["services"]

    assert services["init"]["user"] == "0:0"
    assert services["init"]["restart"] == "no"
    assert _init_command_lines()[0] == "set -eu"
    for name in ("api", "worker"):
        assert services[name]["depends_on"] == {
            "init": {"condition": "service_completed_successfully"}
        }


def test_worker_mounts_the_external_uniq_engine_read_only() -> None:
    worker = _load("compose.yaml")["services"]["worker"]
    mounts = [volume for volume in worker["volumes"] if "video-uniq-engine" in volume]

    assert mounts == [
        "${GENERATOR_UNIQ_ENGINE_HOST_DIR:-/opt/video-uniq-engine}:/opt/video-uniq-engine:ro"
    ]
    # Host source настраивается, container target и read-only режим — нет.
    assert mounts[0].startswith("${GENERATOR_UNIQ_ENGINE_HOST_DIR:-")
    assert mounts[0].endswith(":/opt/video-uniq-engine:ro")
    assert worker["environment"]["GENERATOR_UNIQ_EXECUTABLE"] == (
        "${GENERATOR_UNIQ_EXECUTABLE:-/opt/video-uniq-engine/current/venv/bin/video-uniq-engine}"
    )
    assert worker["environment"]["GENERATOR_UNIQ_WORK_DIR"] == (
        "${GENERATOR_UNIQ_WORK_DIR:-/app/app_data/uniq/work}"
    )
    assert "GENERATOR_UNIQ_CWD" not in worker["environment"]


def test_compose_omits_security_opt_for_snap_docker() -> None:
    services = _load("compose.yaml")["services"]

    # snapd LP#1908448: AppArmor на Linux 1 запрещает exec контейнерам с
    # ограничением привилегий, поэтому security_opt в compose не задаётся.
    for name in ("init", "api", "worker"):
        assert "security_opt" not in services[name]

    assert services["api"]["cap_drop"] == ["ALL"]
    assert services["worker"]["cap_drop"] == ["ALL"]


def test_prefect_client_matches_server() -> None:
    pyproject = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert "prefect>=3.6,<3.7" in pyproject["project"]["dependencies"]


def test_workflow_triggers() -> None:
    triggers = _workflow()["on"]

    assert triggers["push"]["branches"] == ["main"]
    assert triggers["pull_request"]["branches"] == ["main"]
    assert triggers["schedule"] == [{"cron": "0 2 * * *"}]
    assert "workflow_dispatch" in triggers


def test_workflow_jobs_and_permissions() -> None:
    workflow = _workflow()
    jobs = workflow["jobs"]

    assert workflow["permissions"] == {"contents": "read"}
    assert jobs["build-push"]["needs"] == "ci"
    assert jobs["deploy"]["needs"] == "build-push"
    assert jobs["build-push"]["permissions"] == {"contents": "read", "packages": "write"}

    for job_name in ("build-push", "deploy"):
        condition = jobs[job_name]["if"]
        assert "github.ref == 'refs/heads/main'" in condition
        assert "github.event_name == 'schedule'" in condition
        assert "github.event_name == 'workflow_dispatch'" in condition
        assert "github.event_name == 'push'" not in condition


def test_build_push_publishes_latest_and_short_sha() -> None:
    steps = _workflow()["jobs"]["build-push"]["steps"]
    image = next(step for step in steps if step.get("id") == "image")
    build = _build_push_step()

    assert "sha-${GITHUB_SHA::7}" in image["run"]
    assert "date -u" in image["run"]
    tags = build["with"]["tags"]
    assert "ghcr.io/slaid098/content-factory:latest" in tags
    assert "ghcr.io/slaid098/content-factory:${{ steps.image.outputs.tag }}" in tags


def test_build_push_bakes_release_identity() -> None:
    build = _build_push_step()["with"]

    assert "GIT_SHA=${{ github.sha }}" in build["build-args"]
    assert "BUILT_AT=${{ steps.image.outputs.built_at }}" in build["build-args"]


def test_prod_dockerfile_bakes_release_identity() -> None:
    dockerfile = (_ROOT / _PROD_DOCKERFILE).read_text(encoding="utf-8")

    assert "ARG GIT_SHA=unknown" in dockerfile
    assert "ARG BUILT_AT=unknown" in dockerfile
    assert "GIT_SHA=${GIT_SHA}" in dockerfile
    assert "BUILT_AT=${BUILT_AT}" in dockerfile


def test_prod_dockerfile_copies_the_worker_wrapper() -> None:
    dockerfile = (_ROOT / _PROD_DOCKERFILE).read_text(encoding="utf-8")

    assert (
        "COPY scripts/device_access.py scripts/incidents.py scripts/prefect_worker.py "
        "scripts/text_report.py ./scripts/" in dockerfile
    )


def test_prod_dockerfile_does_not_copy_the_legacy_split_migration() -> None:
    dockerfile = (_ROOT / _PROD_DOCKERFILE).read_text(encoding="utf-8")

    assert "migrate_profile_split.py" not in dockerfile
    assert "profile_split.yaml" not in dockerfile
    assert "migrate_profile_contracts.py" not in dockerfile


def test_release_job_contract() -> None:
    workflow = _workflow()
    jobs = workflow["jobs"]
    job = jobs["release"]

    assert job["needs"] == "deploy"
    assert job["if"] == "needs.deploy.outputs.deployed == 'true'"
    assert job["permissions"] == {"contents": "write", "pull-requests": "read"}
    assert jobs["deploy"]["outputs"]["deployed"] == "${{ steps.main_head.outputs.current }}"
    assert job["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert job["env"]["GIT_SHA"] == "${{ github.sha }}"

    checkout = next(step for step in job["steps"] if step.get("uses") == "actions/checkout@v4")
    assert checkout["with"] == {"fetch-depth": 0, "fetch-tags": True}

    runs = "\n".join(step.get("run", "") for step in job["steps"])
    assert "http://127.0.0.1:8000/api/version" in runs
    assert "scripts/release.py" in runs
    assert "GIT_SHA" in runs
    assert "тег ставится на фактический SHA" in runs


def test_deploy_job_contract() -> None:
    job = _workflow()["jobs"]["deploy"]

    assert job["concurrency"] == {"group": "deploy-production", "cancel-in-progress": False}
    for name in _SECRETS:
        assert job["env"][name] == f"${{{{ secrets.{name} }}}}"

    deploy = next(step for step in job["steps"] if step.get("name") == "Deploy")
    assert "sudo -n /usr/local/sbin/content-factory-deploy ${GITHUB_SHA}" in deploy["run"]
    assert "StrictHostKeyChecking=yes" in deploy["run"]


def test_deploy_skips_stale_main_commit() -> None:
    steps = _workflow()["jobs"]["deploy"]["steps"]
    names = [step.get("name") for step in steps]
    guard = next(step for step in steps if step.get("name") == "Check main head")

    assert names.index("Check main head") < names.index("Deploy")
    assert guard["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert 'gh api "repos/${GITHUB_REPOSITORY}/commits/main" --jq .sha' in guard["run"]
    assert "${GITHUB_SHA}" in guard["run"]
    assert "::notice::" in guard["run"]
    assert "Устаревший коммит" in guard["run"]
    assert "деплой пропущен" in guard["run"]
    assert "exit 0" in guard["run"]
    assert "ssh" not in guard["run"]

    current = "steps.main_head.outputs.current == 'true'"
    for name in ("Check deploy secrets", "Install SSH key", "Deploy"):
        step = next(step for step in steps if step.get("name") == name)
        assert step["if"] == current


def test_deploy_script_contract() -> None:
    script = _deploy_script()

    assert script.startswith("#!/usr/bin/env bash\n")
    assert "readonly SHA_PATTERN='^[0-9a-f]{40}$'" in script
    assert 'tag="sha-${sha:0:7}"' in script
    assert "/root/dockers/content-factory" in script
    assert "git fetch" in script
    assert "git reset --hard" in script
    assert "docker compose pull" in script
    assert "docker compose up -d --remove-orphans" in script
    assert "HEALTHCHECK_ATTEMPTS=30" in script
    assert "HEALTHCHECK_INTERVAL=2" in script
    assert "http://127.0.0.1:8000/api/v1/stock" in script
    assert 'export IMAGE_TAG="$previous_tag"' in script
    assert "prefect deploy --all" in script
    assert 'prefect --no-prompt deployment delete --name "stock_topup/stock_topup"' in script
    assert "EUID != 0" in script
    assert "exit 2" in script
    assert "set -x" not in script


def test_deploy_script_checks_worker() -> None:
    script = _deploy_script()

    assert "docker compose ps -q worker" in script
    assert "docker inspect" in script
    assert "--format '{{.State.Status}} {{.RestartCount}} {{.State.ExitCode}}'" in script
    assert ".RestartCount" in script
    assert ".State.RestartCount" not in script
    assert "WORKER_STARTUP_SECONDS=60" in script
    assert "WORKER_STABILITY_SECONDS=15" in script
    assert "docker compose logs" in script
    assert "--tail" in script
    assert "ps -q init" not in script


def test_deploy_script_checks_worker_before_state_write() -> None:
    script = _deploy_script()

    up = script.index("if ! docker compose up -d --remove-orphans --no-build; then")
    worker_check = script.index("if ! workercheck; then")
    state_write = script.index('printf \'%s\\n\' "$tag" >"$STATE_FILE"')

    assert up < worker_check < state_write


def test_deploy_script_never_builds_on_the_host() -> None:
    script = _deploy_script()

    assert script.count("--no-build") == 2
    assert "docker compose up -d --remove-orphans --no-build" in script
    assert "docker compose up -d --remove-orphans;" not in script


def test_deploy_script_delegates_image_cleanup_to_maintenance() -> None:
    script = _deploy_script()

    state_write = script.index('printf \'%s\\n\' "$tag" >"$STATE_FILE"')
    cleanup_call = script.index('"$MAINTENANCE_SCRIPT" images')
    prefect_deploy = script.index("prefect deploy --all")

    assert state_write < cleanup_call < prefect_deploy
    assert 'readonly MAINTENANCE_SCRIPT="/root/dockers/maintenance/disk-maintenance.sh"' in script
    assert "prune_images" not in script
    assert "docker rmi" not in script


def test_deploy_script_image_cleanup_is_best_effort() -> None:
    script = _deploy_script()
    start = script.index('if [[ -x "$MAINTENANCE_SCRIPT" ]]; then')
    end = script.index("\nfi\n", start) + len("\nfi\n")
    block = script[start:end]

    assert '"$MAINTENANCE_SCRIPT" images' in block
    assert "warn" in block
    assert "fail" not in block


def test_deploy_script_rolls_back_when_worker_fails() -> None:
    script = _deploy_script()

    worker_check = script.index("if ! workercheck; then")
    state_write = script.index('printf \'%s\\n\' "$tag" >"$STATE_FILE"')
    failure_block = script[worker_check:state_write]

    assert "if rollback; then" in failure_block
    assert 'fail "проверка worker' in failure_block


def test_deploy_runbook_contract() -> None:
    runbook = (_ROOT / _DEPLOY_README).read_text(encoding="utf-8")

    assert "ghcr.io/slaid098/content-factory" in runbook
    assert "/root/dockers/content-factory" in runbook
    assert "/usr/local/sbin/content-factory-deploy" in runbook
    assert "docker login ghcr.io" in runbook
    assert "IMAGE_TAG" in runbook
    for name in _SECRETS:
        assert name in runbook


def test_deploy_runbook_documents_worker_contract() -> None:
    runbook = (_ROOT / _DEPLOY_README).read_text(encoding="utf-8")

    assert "docker compose ps -q worker" in runbook
    assert "State.Status" in runbook
    assert "RestartCount" in runbook
    assert "State.ExitCode" in runbook
    assert "State.RestartCount" not in runbook
    assert "60 с" in runbook
    assert "15 с" in runbook
    assert "one-shot" in runbook


def test_deploy_runbook_documents_uniq_engine_host_dir() -> None:
    runbook = (_ROOT / _DEPLOY_README).read_text(encoding="utf-8")

    assert "GENERATOR_UNIQ_ENGINE_HOST_DIR" in runbook
    assert "/root/dockers/video-uniq-engine" in runbook
    assert "docker compose up -d --force-recreate worker" in runbook
    assert "test -x /opt/video-uniq-engine/current/venv/bin/video-uniq-engine" in runbook
    assert "test ! -w /opt/video-uniq-engine" in runbook
    assert "profiles --json" in runbook


def _deployment(name: str) -> dict[str, Any]:
    deployments = _load("prefect.yaml")["deployments"]
    return next(deployment for deployment in deployments if deployment["name"] == name)


def test_prefect_supplier_deployments_contract() -> None:
    expected = {
        "collect": ("src/content_factory/flows/collect/flow.py:collect", "collect"),
        "filter": ("src/content_factory/flows/filter/flow.py:filter_batch", "filter_batch"),
        "download": ("src/content_factory/flows/download/flow.py:download_batch", "download_batch"),
        "queries": ("src/content_factory/flows/queries/flow.py:queries", "queries"),
    }

    for name, (entrypoint, flow_name) in expected.items():
        deployment = _deployment(name)

        assert deployment["entrypoint"] == entrypoint
        assert deployment["work_pool"]["name"] == "content-factory"
        assert deployment["concurrency_limit"] == 1
        assert deployment["schedules"] == [
            {
                "slug": "every-15-minutes",
                "cron": "*/15 * * * *",
                "timezone": "UTC",
                "active": True,
            }
        ]

        module = importlib.import_module(f"content_factory.flows.{name}.flow")
        assert callable(getattr(module, flow_name))


def test_prefect_titles_deployment_contract() -> None:
    deployment = _deployment("titles")

    assert deployment["entrypoint"] == "src/content_factory/flows/titles/flow.py:titles"
    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert deployment["schedules"] == [
        {
            "slug": "every-10-minutes",
            "cron": "*/10 * * * *",
            "timezone": "UTC",
            "active": True,
        }
    ]

    module = importlib.import_module("content_factory.flows.titles.flow")
    assert callable(module.titles)


@pytest.mark.parametrize(
    ("name", "entrypoint", "flow_name"),
    [
        (
            "supplier_refill",
            "src/content_factory/flows/supplier_refill/flow.py:supplier_refill",
            "supplier_refill",
        ),
        (
            "recipe_refill",
            "src/content_factory/flows/recipe_refill/flow.py:recipe_refill",
            "recipe_refill",
        ),
    ],
)
def test_prefect_new_refill_deployment_contract(
    name: str,
    entrypoint: str,
    flow_name: str,
) -> None:
    deployment = _deployment(name)

    assert deployment["entrypoint"] == entrypoint
    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert deployment["schedules"] == [
        {
            "slug": "every-15-minutes",
            "cron": "*/15 * * * *",
            "timezone": "UTC",
            "active": True,
        }
    ]

    module = importlib.import_module(f"content_factory.flows.{name}.flow")
    assert callable(getattr(module, flow_name))


def test_prefect_declares_all_deployments() -> None:
    names = [deployment["name"] for deployment in _load("prefect.yaml")["deployments"]]

    assert names == [
        "collect",
        "filter",
        "download",
        "queries",
        "titles",
        "supplier_refill",
        "recipe_refill",
        "profiles_describe",
        "generator_recovery",
        "content-factory-incidents-prune",
        "llm_tick",
        "local_tick",
        "generate_tick",
        "supplier_session",
    ]


def test_prefect_legacy_deployments_are_gone() -> None:
    deployments = _load("prefect.yaml")["deployments"]
    names = {deployment["name"] for deployment in deployments}
    legacy = {
        "generate_batch",
        "text_batch",
        "assembly_batch",
        "overlay_batch",
        "profile_refill",
        "uniq_batch",
        "uniq_qc",
        "uniq_text_batch",
        "uniq_assembly_batch",
        "uniq_shadow",
        "source_intake",
    }

    assert names.isdisjoint(legacy)
    assert not any(
        legacy_name in str(item.get("entrypoint", ""))
        for item in deployments
        for legacy_name in legacy
    )


def test_prefect_legacy_flow_directories_are_gone() -> None:
    flows = _ROOT / "src/content_factory/flows"

    for name in (
        "uniq_batch",
        "uniq_qc",
        "uniq_shadow",
        "source_intake",
        "generate_batch",
        "text_batch",
        "assembly_batch",
        "overlay_batch",
        "profile_refill",
    ):
        assert not (flows / name).exists()
    assert not (flows / "shared" / "uniq.py").exists()


def test_prefect_omits_step_run_deployment() -> None:
    names = {deployment["name"] for deployment in _load("prefect.yaml")["deployments"]}

    assert "step_run" not in names
    assert (_ROOT / "src/content_factory/flows/step_run/flow.py").is_file()


def test_prefect_profiles_describe_deployment_contract() -> None:
    deployment = _deployment("profiles_describe")

    assert deployment["entrypoint"] == (
        "src/content_factory/flows/profiles_describe/flow.py:profiles_describe"
    )
    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert deployment["schedules"] == [
        {
            "slug": "daily",
            "cron": "0 4 * * *",
            "timezone": "UTC",
            "active": True,
        }
    ]

    module = importlib.import_module("content_factory.flows.profiles_describe.flow")
    assert callable(module.profiles_describe)


def test_prefect_generator_recovery_deployment_contract() -> None:
    deployment = _deployment("generator_recovery")

    assert deployment["entrypoint"] == (
        "src/content_factory/flows/generator_recovery/flow.py:generator_recovery"
    )
    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert deployment["schedules"] == [
        {
            "slug": "every-2-minutes",
            "cron": "*/2 * * * *",
            "timezone": "UTC",
            "active": True,
        }
    ]

    module = importlib.import_module("content_factory.flows.generator_recovery.flow")
    assert callable(module.generator_recovery)


def test_prefect_incidents_prune_deployment_contract() -> None:
    deployment = _deployment("content-factory-incidents-prune")

    assert deployment["entrypoint"] == (
        "src/content_factory/flows/incidents/flow.py:content_factory_incidents_prune"
    )
    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert deployment["schedules"] == [
        {
            "slug": "daily",
            "cron": "0 4 * * *",
            "timezone": "UTC",
            "active": True,
        }
    ]

    module = importlib.import_module("content_factory.flows.incidents.flow")
    assert callable(module.content_factory_incidents_prune)


def test_prefect_generate_tick_deployment_contract() -> None:
    deployment = _deployment("generate_tick")

    assert deployment["entrypoint"] == (
        "src/content_factory/flows/generate_tick/flow.py:generate_tick"
    )
    assert deployment["work_pool"]["name"] == "content-factory"
    assert deployment["concurrency_limit"] == 1
    assert deployment["schedules"] == [
        {
            "slug": "every-10-minutes",
            "cron": "*/10 * * * *",
            "timezone": "UTC",
            "active": True,
        }
    ]

    module = importlib.import_module("content_factory.flows.generate_tick.flow")
    assert callable(module.generate_tick)
