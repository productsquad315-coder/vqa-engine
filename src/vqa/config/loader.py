"""Loads and validates a QA project directory: qa.yaml, resources.yaml,
cases/*.yaml -- against both their own shapes (Pydantic) and the Contract
Model (cross-validation). Every error found across the whole pass is
collected and reported together; nothing raises on the first problem.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, Optional

import yaml
from pydantic import ValidationError

from ..contract import ContractModel
from .errors import ConfigError, ConfigValidationError
from .local_secrets import LocalSecretsError, load_local_secrets
from .models import AllExcept, CaseDef, CommitmentsConfig, QAConfig, ResourcesConfig
from .secrets import resolve_secrets
from ..safe_input import CONFIG_LIMITS, SafeInputError, load_document

QA_YAML = "qa.yaml"
RESOURCES_YAML = "resources.yaml"
CASES_DIR = "cases"
COMMITMENTS_YAML = "commitments.yaml"


@dataclass
class LoadedCases:
    """Case definitions grouped by source file, in load order."""

    by_file: dict[str, list[CaseDef]] = field(default_factory=dict)

    def all_files_sorted(self) -> list[str]:
        return sorted(self.by_file.keys())

    def iter_in_order(self):
        """(file, case) pairs, files alphabetical, cases in file order."""
        for filename in self.all_files_sorted():
            for case in self.by_file[filename]:
                yield filename, case


@dataclass(repr=False)
class QAProject:
    """Everything a `qa lint`/`qa plan`/`qa run` needs, fully validated."""

    project_dir: Path
    contract: ContractModel
    qa_config: QAConfig
    resources: ResourcesConfig
    cases: LoadedCases
    commitments: CommitmentsConfig
    secret_field_paths: set[str] = field(default_factory=set)
    secret_values: dict[str, str] = field(default_factory=dict)

    def __repr__(self) -> str:
        # The default dataclass repr would print qa_config (environment
        # headers hold resolved credentials) and secret_values into any
        # traceback or pytest failure display that shows this object.
        return f"QAProject(project_dir={str(self.project_dir)!r}, <config and secrets hidden>)"


def _read_yaml(path: Path, file_label: str, errors: list[ConfigError]) -> Optional[Any]:
    """The parsed YAML, or None (with a ConfigError appended, same as every
    other config problem) if the file isn't even valid YAML syntax -- found
    via an adversarial pass where a syntactically broken qa.yaml instead
    crashed with a raw, uncaught yaml.scanner.ScannerError traceback, unlike
    every other kind of config mistake in this loader."""
    try:
        # YAML 1.2 scalars (`yes`/`no`/`on` stay text), duplicate keys and
        # leading-zero numbers are errors, size/depth/alias-bomb limits: see
        # vqa/safe_input.py.
        loaded = load_document(path, CONFIG_LIMITS, label=file_label, reject_leading_zero_numbers=True)
    except SafeInputError as exc:
        errors.append(ConfigError(file_label, "<file>", str(exc).removeprefix(file_label).lstrip(" ,") or str(exc)))
        return None
    return {} if loaded is None else loaded


def _pydantic_errors_to_config_errors(exc: ValidationError, file_label: str) -> list[ConfigError]:
    errors = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        errors.append(ConfigError(file=file_label, field=loc, message=err["msg"]))
    return errors


def _slugify(name: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in name.strip().lower()).strip("_")


def load_qa_project(
    project_dir: Path | str,
    spec_path_override: Optional[Path] = None,
    allow_unresolved_secrets: bool = False,
) -> QAProject:
    """Load + validate an entire project directory.

    Raises ConfigValidationError (carrying every error found) if anything is
    wrong. Returns a fully-formed QAProject on success.
    """
    project_dir = Path(project_dir)
    errors: list[ConfigError] = []
    secret_field_paths: set[str] = set()
    secret_values: dict[str, str] = {}

    local_secrets: dict[str, str] = {}
    try:
        local_secrets = load_local_secrets(project_dir)
    except LocalSecretsError as exc:
        errors.append(ConfigError(".secrets.yaml", "<file>", str(exc)))

    # --- qa.yaml -----------------------------------------------------
    qa_yaml_path = project_dir / QA_YAML
    qa_config: Optional[QAConfig] = None
    if not qa_yaml_path.is_file():
        errors.append(ConfigError(
            QA_YAML, "<file>",
            f"No qa.yaml in {project_dir}"
            + ("" if project_dir.is_dir() else " (that folder does not exist)")
            + ", so this folder is not a Govi Testing Engine project yet. "
            "Start from your OpenAPI file with `qa new openapi.json`, answer a few questions with `qa init`, "
            "or see how it works first with `qa demo`.",
        ))
    else:
        raw = _read_yaml(qa_yaml_path, QA_YAML, errors)
        if raw is not None:
            resolution = resolve_secrets(raw, QA_YAML, local_secrets, allow_unresolved=allow_unresolved_secrets)
            errors.extend(resolution.errors)
            secret_field_paths |= resolution.secret_field_paths
            secret_values.update(resolution.secret_values)
            try:
                qa_config = QAConfig.model_validate(resolution.resolved)
            except ValidationError as exc:
                errors.extend(_pydantic_errors_to_config_errors(exc, QA_YAML))

    # --- spec / contract ----------------------------------------------
    contract: Optional[ContractModel] = None
    if qa_config is not None and qa_config.spec is None and spec_path_override is None:
        # UI-only project: no API spec, so no operations to generate from.
        contract = ContractModel(spec_path="", operations=())
    elif qa_config is not None:
        spec_path = spec_path_override or (project_dir / qa_config.spec)
        try:
            from ..contract import load_contract

            contract = load_contract(spec_path)
        except Exception as exc:  # SpecLoadError or ValueError (dup ids)
            errors.append(ConfigError(QA_YAML, "spec", str(exc)))

    # --- resources.yaml -------------------------------------------------
    resources_path = project_dir / RESOURCES_YAML
    resources = ResourcesConfig()
    if resources_path.is_file():
        raw = _read_yaml(resources_path, RESOURCES_YAML, errors)
        if raw is not None:
            resolution = resolve_secrets(raw, RESOURCES_YAML, local_secrets, allow_unresolved=allow_unresolved_secrets)
            errors.extend(resolution.errors)
            secret_field_paths |= resolution.secret_field_paths
            secret_values.update(resolution.secret_values)
            try:
                resources = ResourcesConfig.model_validate(resolution.resolved)
            except ValidationError as exc:
                errors.extend(_pydantic_errors_to_config_errors(exc, RESOURCES_YAML))

    # --- data/*.yaml: resolved later by baseline/qa_data.py, but any
    # ${secret:}/${env:} value in them still lands in plan.json, so the
    # project must know those values to mask them.
    for data_path in [project_dir / "data" / "common.yaml", *sorted((project_dir / "data" / "env").glob("*.yaml"))]:
        if not data_path.is_file():
            continue
        try:
            with data_path.open("r", encoding="utf-8") as fh:
                raw_data = yaml.safe_load(fh)
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue  # qa_data.py reports an unreadable data file with its own error
        secret_values.update(resolve_secrets(raw_data, str(data_path.name), local_secrets, allow_unresolved=True).secret_values)

    # --- cases/*.yaml -----------------------------------------------------
    cases = LoadedCases()
    cases_dir = project_dir / CASES_DIR
    if cases_dir.is_dir():
        for case_file in sorted(cases_dir.glob("*.yaml")) + sorted(cases_dir.glob("*.yml")):
            file_label = f"{CASES_DIR}/{case_file.name}"
            raw = _read_yaml(case_file, file_label, errors)
            if raw is None:
                continue  # not valid YAML at all -- the error above already names it
            if raw == {}:
                raw = []
            if not isinstance(raw, list):
                errors.append(ConfigError(file_label, "<root>", "must be a YAML list of cases"))
                continue
            resolution = resolve_secrets(raw, file_label, local_secrets, allow_unresolved=allow_unresolved_secrets)
            errors.extend(resolution.errors)
            secret_field_paths |= resolution.secret_field_paths
            secret_values.update(resolution.secret_values)
            file_cases: list[CaseDef] = []
            for idx, item in enumerate(resolution.resolved):
                try:
                    file_cases.append(CaseDef.model_validate(item))
                except ValidationError as exc:
                    prefixed = [
                        ConfigError(file_label, f"[{idx}].{e.field}", e.message)
                        for e in _pydantic_errors_to_config_errors(exc, file_label)
                    ]
                    errors.extend(prefixed)
            cases.by_file[case_file.name] = file_cases

    errors.extend(_duplicate_case_id_errors(CASES_DIR, ((f, c.name) for f, c in cases.iter_in_order())))

    # --- commitments.yaml (optional) ---------------------------------------
    commitments = CommitmentsConfig()
    commitments_path = project_dir / COMMITMENTS_YAML
    if commitments_path.is_file():
        raw = _read_yaml(commitments_path, COMMITMENTS_YAML, errors)
        if raw is not None:
            payload = raw if isinstance(raw, dict) else {"commitments": raw}
            try:
                commitments = CommitmentsConfig.model_validate(payload)
            except ValidationError as exc:
                errors.extend(_pydantic_errors_to_config_errors(exc, COMMITMENTS_YAML))

    # --- cross-validation against the Contract Model -----------------------
    if contract is not None:
        errors.extend(_cross_validate_resources(resources, contract, RESOURCES_YAML))
        if qa_config is not None:
            errors.extend(_cross_validate_tenant_scoping(resources, qa_config, RESOURCES_YAML))
            for index, pagination in enumerate(qa_config.pagination):
                if not contract.has(pagination.operation):
                    errors.append(
                        ConfigError(
                            QA_YAML,
                            f"pagination[{index}].operation",
                            f"unknown operationId: {pagination.operation!r}",
                        )
                    )
            for index, job in enumerate(qa_config.async_jobs):
                for field, operation_id in (("start_operation", job.start_operation), ("poll.operation", job.poll.operation)):
                    if not contract.has(operation_id):
                        errors.append(ConfigError(QA_YAML, f"async_jobs[{index}].{field}", f"unknown operationId: {operation_id!r}"))
            for index, rule in enumerate(qa_config.rate_limits):
                if not contract.has(rule.operation):
                    errors.append(ConfigError(QA_YAML, f"rate_limits[{index}].operation", f"unknown operationId: {rule.operation!r}"))
            for index, rule in enumerate(qa_config.method_enforcement):
                if not contract.has(rule.operation):
                    errors.append(ConfigError(QA_YAML, f"method_enforcement[{index}].operation", f"unknown operationId: {rule.operation!r}"))
                elif contract.get(rule.operation).method == rule.method:
                    errors.append(ConfigError(
                        QA_YAML,
                        f"method_enforcement[{index}].method",
                        f"{rule.method} is already the declared method for {rule.operation!r}; choose an undeclared method",
                    ))
            for index, rule in enumerate(qa_config.collection_invariants):
                if not contract.has(rule.operation):
                    errors.append(ConfigError(QA_YAML, f"collection_invariants[{index}].operation", f"unknown operationId: {rule.operation!r}"))
        for filename, case_list in cases.by_file.items():
            file_label = f"{CASES_DIR}/{filename}"
            for idx, case in enumerate(case_list):
                errors.extend(_cross_validate_case(case, contract, file_label, idx))

    if errors:
        # Stable, deterministic ordering for reproducible lint output.
        errors.sort(key=lambda e: (e.file, e.field, e.message))
        raise ConfigValidationError(errors)

    assert qa_config is not None and contract is not None
    return QAProject(
        project_dir=project_dir,
        contract=contract,
        qa_config=qa_config,
        resources=resources,
        cases=cases,
        commitments=commitments,
        secret_field_paths=secret_field_paths,
        secret_values=secret_values,
    )


def _duplicate_case_id_errors(directory: str, named_cases) -> list[ConfigError]:
    """Stable test IDs are `<kind>.<file stem>.<slug of name>`, so two cases whose
    names slugify the same within one file stem (or `a.yaml` next to `a.yml`)
    would otherwise reach plan assembly and crash with a raw traceback."""
    seen: dict[tuple[str, str], str] = {}
    errors: list[ConfigError] = []
    for filename, name in named_cases:
        key = (filename.rsplit(".", 1)[0].casefold(), _slugify(name))
        if key in seen:
            first = seen[key]
            where = f"{directory}/{filename}"
            errors.append(
                ConfigError(
                    where,
                    f"name: {name!r}",
                    f"duplicate case name (collides with {first!r}); case names must be unique after "
                    f"lower-casing and replacing punctuation, because they form the stable test ID",
                )
            )
        else:
            seen[key] = name
    return errors


def _cross_validate_resources(
    resources: ResourcesConfig, contract: ContractModel, file_label: str
) -> list[ConfigError]:
    errors: list[ConfigError] = []

    for name, res in resources.resources.items():
        for op_id in res.created_by:
            if not contract.has(op_id):
                errors.append(
                    ConfigError(
                        file_label,
                        f"resources.{name}.created_by",
                        f"unknown operationId: {op_id!r}",
                    )
                )
        if res.generated_id is not None:
            known_body_fields = {
                field_name
                for op_id in res.created_by
                if contract.has(op_id)
                for field_name in (
                    (contract.get(op_id).request_body_schema or {}).get("properties") or {}
                )
            }
            if known_body_fields and res.generated_id.field not in known_body_fields:
                errors.append(
                    ConfigError(
                        file_label,
                        f"resources.{name}.generated_id.field",
                        f"{res.generated_id.field!r} is not a property of {res.created_by!r}'s request body",
                    )
                )
        if not contract.has(res.cleanup.operation):
            errors.append(
                ConfigError(
                    file_label,
                    f"resources.{name}.cleanup.operation",
                    f"unknown operationId: {res.cleanup.operation!r}",
                )
            )
        if res.read is not None and not contract.has(res.read.operation):
            errors.append(
                ConfigError(
                    file_label,
                    f"resources.{name}.read.operation",
                    f"unknown operationId: {res.read.operation!r}",
                )
            )
        if (
            res.lifecycle is not None
            and res.lifecycle.update is not None
            and not contract.has(res.lifecycle.update.operation)
        ):
            errors.append(
                ConfigError(
                    file_label,
                    f"resources.{name}.lifecycle.update.operation",
                    f"unknown operationId: {res.lifecycle.update.operation!r}",
                )
            )

    for name, steps in resources.fixtures.items():
        for i, step in enumerate(steps):
            if not contract.has(step.operation):
                errors.append(
                    ConfigError(
                        file_label,
                        f"fixtures.{name}[{i}].operation",
                        f"unknown operationId: {step.operation!r}",
                    )
                )

    fixture_names = set(resources.fixtures.keys())
    # Explicit placeholder chains can be checked offline; implicit bindings
    # are also protected by the runtime cycle guard after captured IDs are
    # considered, which avoids rejecting a valid multi-step fixture.
    placeholder = re.compile(r"^<fixture:([^>]+)>$")
    def referenced(node: Any) -> set[str]:
        if isinstance(node, str):
            match = placeholder.fullmatch(node)
            return {match.group(1)} if match else set()
        if isinstance(node, dict):
            return set().union(*(referenced(value) for value in node.values()))
        if isinstance(node, list):
            return set().union(*(referenced(value) for value in node))
        return set()
    graph = {
        name: set().union(*(referenced({"path": step.path, "body": step.body, "query": step.query}) for step in steps))
        for name, steps in resources.fixtures.items()
    }
    visiting: set[str] = set()
    visited: set[str] = set()
    def walk(name: str, chain: tuple[str, ...]) -> None:
        if name in visiting:
            errors.append(ConfigError(file_label, f"fixtures.{name}", "dependency cycle: " + " -> ".join((*chain, name))))
            return
        if name in visited:
            return
        visiting.add(name)
        for dependency in sorted(graph.get(name, ())):
            if dependency in fixture_names:
                walk(dependency, (*chain, name))
            else:
                errors.append(ConfigError(file_label, f"fixtures.{name}", f"unknown fixture: {dependency!r}"))
        visiting.remove(name)
        visited.add(name)
    for fixture_name in sorted(fixture_names):
        walk(fixture_name, ())
    all_op_ids = set(contract.by_operation_id.keys())
    for key, value in resources.bind.items():
        if isinstance(value, dict):
            if key not in all_op_ids:
                errors.append(
                    ConfigError(
                        file_label,
                        f"bind.{key}",
                        f"not a known operationId, but its value is a per-operation binding map",
                    )
                )
            for field_path, fixture_name in value.items():
                if fixture_name not in fixture_names:
                    errors.append(
                        ConfigError(
                            file_label,
                            f"bind.{key}.{field_path}",
                            f"unknown fixture: {fixture_name!r}",
                        )
                    )
        else:
            if value not in fixture_names:
                errors.append(
                    ConfigError(file_label, f"bind.{key}", f"unknown fixture: {value!r}")
                )

    for name, injection in resources.transactional_integrity.items():
        steps = resources.fixtures.get(name)
        if steps is None:
            errors.append(
                ConfigError(
                    file_label,
                    f"transactional_integrity.{name}",
                    f"no fixture named {name!r} in `fixtures` to inject a failure into",
                )
            )
            continue
        if injection.state_check is not None and not contract.has(injection.state_check.operation):
            errors.append(
                ConfigError(
                    file_label,
                    f"transactional_integrity.{name}.state_check.operation",
                    f"unknown operationId: {injection.state_check.operation!r}",
                )
            )
        # Need a step AFTER after_step to inject the failure into, so
        # after_step can range from 0 to len(steps) - 2.
        if injection.after_step > len(steps) - 2:
            errors.append(
                ConfigError(
                    file_label,
                    f"transactional_integrity.{name}.after_step",
                    f"fixture {name!r} has {len(steps)} step(s); after_step={injection.after_step} leaves no "
                    f"later step to inject a failure into (must be at most {len(steps) - 2})",
                )
            )

    for index, transition in enumerate(resources.transitions):
        resource = resources.resources.get(transition.resource)
        if resource is None:
            errors.append(
                ConfigError(
                    file_label,
                    f"transitions[{index}].resource",
                    f"unknown resource: {transition.resource!r}",
                )
            )
        elif resource.read is None:
            errors.append(
                ConfigError(
                    file_label,
                    f"transitions[{index}].resource",
                    "transition workflows require the resource's `read` definition for final-state verification",
                )
            )
        steps_to_validate = [
            *(('setup', step) for step in transition.setup),
            ('allowed', transition.allowed),
            ('forbidden', transition.forbidden),
        ]
        for label, step in steps_to_validate:
            if not contract.has(step.operation):
                errors.append(
                    ConfigError(
                        file_label,
                        f"transitions[{index}].{label}.operation",
                        f"unknown operationId: {step.operation!r}",
                    )
                )

    return errors


def _cross_validate_tenant_scoping(
    resources: ResourcesConfig, qa_config: QAConfig, file_label: str
) -> list[ConfigError]:
    """G7: any tenant_scoped resource needs a fixture with the SAME NAME to
    build a fresh instance from (the existing resource-name/fixture-name
    convention resources.yaml already uses elsewhere), and every declared
    environment needs secondary_tenant_headers configured -- validated for
    ALL environments up front (matching how ${secret:...} resolution already
    requires every environment's secrets to resolve at load time, not just
    the one about to be used)."""
    errors: list[ConfigError] = []
    tenant_scoped = {name: res for name, res in resources.resources.items() if res.tenant_scoped}
    if not tenant_scoped:
        return errors

    for name in tenant_scoped:
        if name not in resources.fixtures:
            errors.append(
                ConfigError(
                    file_label,
                    f"resources.{name}",
                    f"tenant_scoped: true but no fixture named {name!r} exists to build a fresh "
                    f"instance -- resources.yaml's fixtures section needs a fixture with this same name",
                )
            )

    for env_name, env in qa_config.environments.items():
        if not env.secondary_tenant_headers:
            errors.append(
                ConfigError(
                    "qa.yaml",
                    f"environments.{env_name}.secondary_tenant_headers",
                    f"required because resource(s) {sorted(tenant_scoped)} are tenant_scoped, but not configured",
                )
            )

    return errors


def _cross_validate_case(
    case: CaseDef, contract: ContractModel, file_label: str, idx: int
) -> list[ConfigError]:
    errors: list[ConfigError] = []
    prefix = f"[{idx}] ({case.name})"

    if case.operation is not None and not contract.has(case.operation):
        errors.append(
            ConfigError(file_label, f"{prefix}.operation", f"unknown operationId: {case.operation!r}")
        )
    elif case.operation is not None:
        errors.extend(_unknown_path_params(contract, case.operation, case.path, file_label, f"{prefix}.path"))

    if case.operations is not None:
        all_ids = [op.operation_id for op in contract.operations]
        if isinstance(case.operations, AllExcept):
            for op_id in case.operations.all_except:
                if op_id not in all_ids:
                    errors.append(
                        ConfigError(
                            file_label,
                            f"{prefix}.operations.all_except",
                            f"unknown operationId: {op_id!r}",
                        )
                    )
        else:
            for op_id in case.operations:
                if op_id not in all_ids:
                    errors.append(
                        ConfigError(
                            file_label, f"{prefix}.operations", f"unknown operationId: {op_id!r}"
                        )
                    )

    if case.workflow is not None:
        for i, step in enumerate(case.workflow):
            if not contract.has(step.operation):
                errors.append(
                    ConfigError(
                        file_label,
                        f"{prefix}.workflow[{i}].operation",
                        f"unknown operationId: {step.operation!r}",
                    )
                )
            else:
                errors.extend(
                    _unknown_path_params(contract, step.operation, step.path, file_label, f"{prefix}.workflow[{i}].path")
                )

    if case.cleanup is not None and not contract.has(case.cleanup.operation):
        errors.append(
            ConfigError(
                file_label,
                f"{prefix}.cleanup.operation",
                f"unknown operationId: {case.cleanup.operation!r}",
            )
        )

    if case.workflow is not None:
        errors.extend(_workflow_variable_errors(case, file_label, prefix))

    return errors


_VARIABLE_TOKEN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _tokens_in(value: Any) -> set[str]:
    if isinstance(value, str):
        return set(_VARIABLE_TOKEN.findall(value))
    if isinstance(value, dict):
        return set().union(*(_tokens_in(item) for item in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_tokens_in(item) for item in value)) if value else set()
    return set()


def _workflow_variable_errors(case: CaseDef, file_label: str, prefix: str) -> list[ConfigError]:
    """`${name}` must name a value an EARLIER step saved (or `run_id`), and a
    name may be saved once. The runtime only discovers either mistake after the
    earlier steps have already created data."""
    errors: list[ConfigError] = []
    available = {"run_id"}
    saved_by: dict[str, int] = {}
    for index, step in enumerate(case.workflow or []):
        used = _tokens_in([step.path, step.body, step.query, step.headers, step.expect.model_dump() if step.expect else None])
        for name in sorted(used - available):
            errors.append(ConfigError(
                file_label, f"{prefix}.workflow[{index}]",
                f"${{{name}}} is used before any earlier step saves it"
                + (f" (a later step, {saved_by_step(case, name)}, saves it)" if saved_by_step(case, name) else ""),
            ))
        for name in step.save:
            if name in saved_by:
                errors.append(ConfigError(
                    file_label, f"{prefix}.workflow[{index}].save.{name}",
                    f"${{{name}}} is already saved by step {saved_by[name] + 1}; use a different name",
                ))
            saved_by.setdefault(name, index)
            available.add(name)
    if case.cleanup is not None:
        for name in sorted(_tokens_in([case.cleanup.path, case.cleanup.body, case.cleanup.query]) - available):
            errors.append(ConfigError(
                file_label, f"{prefix}.cleanup", f"${{{name}}} is never saved by any workflow step",
            ))
    return errors


def saved_by_step(case: CaseDef, name: str) -> str:
    for index, step in enumerate(case.workflow or []):
        if name in step.save:
            return f"step {index + 1}"
    return ""


def _unknown_path_params(
    contract: ContractModel, operation_id: str, path: dict[str, Any], file_label: str, field_name: str
) -> list[ConfigError]:
    """A path override naming a parameter the operation's path template doesn't
    have is a typo that would otherwise be dropped silently (and leave the real
    parameter unbound)."""
    known = {p.name for p in contract.get(operation_id).path_parameters}
    return [
        ConfigError(
            file_label,
            f"{field_name}.{name}",
            f"{operation_id!r} has no path parameter {name!r}"
            + (f" (its path parameters: {', '.join(sorted(known))})" if known else " (it has no path parameters)"),
        )
        for name in path
        if name not in known
    ]


def case_slug(name: str) -> str:
    """Slug used in stable declared-case test IDs: case.<file>.<slug>."""
    return _slugify(name)
