"""Loads and validates a QA project directory: qa.yaml, resources.yaml,
cases/*.yaml -- against both their own shapes (Pydantic) and the Contract
Model (cross-validation). Every error found across the whole pass is
collected and reported together; nothing raises on the first problem.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import ValidationError

from ..contract import ContractModel
from .errors import ConfigError, ConfigValidationError
from .local_secrets import LocalSecretsError, load_local_secrets
from .models import AllExcept, CaseDef, CommitmentsConfig, QAConfig, ResourcesConfig, UICaseDef
from .secrets import resolve_secrets

QA_YAML = "qa.yaml"
RESOURCES_YAML = "resources.yaml"
CASES_DIR = "cases"
UI_CASES_DIR = "ui_cases"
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


@dataclass
class LoadedUICases:
    """Declared UI cases grouped by source file, in load order."""

    by_file: dict[str, list[UICaseDef]] = field(default_factory=dict)

    def iter_in_order(self):
        for filename in sorted(self.by_file):
            for case in self.by_file[filename]:
                yield filename, case


@dataclass
class QAProject:
    """Everything a `qa lint`/`qa plan`/`qa run` needs, fully validated."""

    project_dir: Path
    contract: ContractModel
    qa_config: QAConfig
    resources: ResourcesConfig
    cases: LoadedCases
    commitments: CommitmentsConfig
    secret_field_paths: set[str] = field(default_factory=set)
    ui_cases: LoadedUICases = field(default_factory=LoadedUICases)


def _read_yaml(path: Path, file_label: str, errors: list[ConfigError]) -> Optional[Any]:
    """The parsed YAML, or None (with a ConfigError appended, same as every
    other config problem) if the file isn't even valid YAML syntax -- found
    via an adversarial pass where a syntactically broken qa.yaml instead
    crashed with a raw, uncaught yaml.scanner.ScannerError traceback, unlike
    every other kind of config mistake in this loader."""
    try:
        with path.open("r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        errors.append(ConfigError(file_label, "<file>", f"not valid YAML: {exc}"))
        return None


def _pydantic_errors_to_config_errors(exc: ValidationError, file_label: str) -> list[ConfigError]:
    errors = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        errors.append(ConfigError(file=file_label, field=loc, message=err["msg"]))
    return errors


def _slugify(name: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in name.strip().lower()).strip("_")


def load_qa_project(project_dir: Path | str, spec_path_override: Optional[Path] = None) -> QAProject:
    """Load + validate an entire project directory.

    Raises ConfigValidationError (carrying every error found) if anything is
    wrong. Returns a fully-formed QAProject on success.
    """
    project_dir = Path(project_dir)
    errors: list[ConfigError] = []
    secret_field_paths: set[str] = set()

    local_secrets: dict[str, str] = {}
    try:
        local_secrets = load_local_secrets(project_dir)
    except LocalSecretsError as exc:
        errors.append(ConfigError(".secrets.yaml", "<file>", str(exc)))

    # --- qa.yaml -----------------------------------------------------
    qa_yaml_path = project_dir / QA_YAML
    qa_config: Optional[QAConfig] = None
    if not qa_yaml_path.is_file():
        errors.append(ConfigError(QA_YAML, "<file>", "file not found"))
    else:
        raw = _read_yaml(qa_yaml_path, QA_YAML, errors)
        if raw is not None:
            resolution = resolve_secrets(raw, QA_YAML, local_secrets)
            errors.extend(resolution.errors)
            secret_field_paths |= resolution.secret_field_paths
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
            resolution = resolve_secrets(raw, RESOURCES_YAML, local_secrets)
            errors.extend(resolution.errors)
            secret_field_paths |= resolution.secret_field_paths
            try:
                resources = ResourcesConfig.model_validate(resolution.resolved)
            except ValidationError as exc:
                errors.extend(_pydantic_errors_to_config_errors(exc, RESOURCES_YAML))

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
            resolution = resolve_secrets(raw, file_label, local_secrets)
            errors.extend(resolution.errors)
            secret_field_paths |= resolution.secret_field_paths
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

    # --- ui_cases/*.yaml (optional) ------------------------------------------
    # Deliberately NOT run through resolve_secrets: a `${secret:NAME}` inside
    # a UI step (a login password, say) stays a literal token in the plan and
    # results, and is only resolved at the moment the browser types it --
    # otherwise the real secret would be written into plan.json.
    ui_cases = LoadedUICases()
    ui_cases_dir = project_dir / UI_CASES_DIR
    if ui_cases_dir.is_dir():
        for case_file in sorted(ui_cases_dir.glob("*.yaml")) + sorted(ui_cases_dir.glob("*.yml")):
            file_label = f"{UI_CASES_DIR}/{case_file.name}"
            raw = _read_yaml(case_file, file_label, errors)
            if raw is None:
                continue  # not valid YAML at all -- the error above already names it
            if raw == {}:
                raw = []
            if not isinstance(raw, list):
                errors.append(ConfigError(file_label, "<root>", "must be a YAML list of UI cases"))
                continue
            parsed: list[UICaseDef] = []
            for idx, item in enumerate(raw):
                try:
                    parsed.append(UICaseDef.model_validate(item))
                except ValidationError as exc:
                    errors.extend(
                        ConfigError(file_label, f"[{idx}].{e.field}", e.message)
                        for e in _pydantic_errors_to_config_errors(exc, file_label)
                    )
            ui_cases.by_file[case_file.name] = parsed

    if qa_config is not None:
        errors.extend(_cross_validate_ui(qa_config, ui_cases))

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
        ui_cases=ui_cases,
    )


def _cross_validate_ui(qa_config: QAConfig, ui_cases: LoadedUICases) -> list[ConfigError]:
    """Anything UI-related needs somewhere to point the browser: every
    declared environment must have a ui_url (checked for ALL of them, the
    same up-front strictness secrets and secondary tenant headers get)."""
    uses_ui = qa_config.ui is not None or any(ui_cases.by_file.values())
    if not uses_ui:
        return []
    return [
        ConfigError(
            QA_YAML,
            f"environments.{name}.ui_url",
            "required because this project has UI checks (a `ui:` section or ui_cases/), "
            "but this environment has no ui_url",
        )
        for name, env in qa_config.environments.items()
        if not env.ui_url
    ]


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

    if case.cleanup is not None and not contract.has(case.cleanup.operation):
        errors.append(
            ConfigError(
                file_label,
                f"{prefix}.cleanup.operation",
                f"unknown operationId: {case.cleanup.operation!r}",
            )
        )

    return errors


def case_slug(name: str) -> str:
    """Slug used in stable declared-case test IDs: case.<file>.<slug>."""
    return _slugify(name)
