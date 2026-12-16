"""Conservative, offline resource and lifecycle suggestions from a contract.

The output of this module is a review artifact.  It is never merged into the
active project configuration and none of the inferred operations are called.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

import yaml

from ..contract.model import ContractModel, Operation, Parameter


@dataclass(frozen=True)
class FixtureProposal:
    name: str
    create_operation: str
    read_operation: str
    id_field: str
    path_parameter: str
    collection_path: str
    cleanup_operation: str | None = None
    not_found_status: int | None = None
    # A PUT/PATCH on the exact item route, proposed only with a string field
    # that its JSON body AND the read response both declare.
    update_operation: str | None = None
    update_field: str | None = None
    update_status: int | None = None  # the update's single declared success status
    read_status: int | None = None  # the read's single declared success status
    # Operations on the same *item* route that can safely receive this
    # fixture's ID.  We deliberately do not infer nested routes or routes
    # with extra path parameters: an ID-looking field is not enough evidence
    # that two resources are interchangeable.
    reusable_operations: tuple[str, ...] = ()
    # Part 1: `id_field` is CLIENT-settable in the create's own request body
    # (see `_client_settable_body_fields`) -- the response could just as
    # easily be echoing something that already existed as confirming what
    # this create just made. Rather than reject the link, Govi Testing Engine itself
    # generates a fresh, obviously-test value for this exact request-body
    # field and binds read/cleanup to that exact value: there is no more
    # ambiguity about "did this read what we just created" because Govi Testing Engine chose
    # the id. None for a proposal whose id was genuinely server-confirmed.
    generated_id_field: str | None = None
    generated_id_kind: str | None = None  # "integer" | "uuid" -- see execution/fixtures.generate_test_id_value
    # Part 2: set when `suggest_fixtures_report()` could not confidently
    # resolve this link even with Part 1's upgrade (e.g. several equally
    # plausible response id fields, or none at all) but still had enough
    # structure (one create, one read, a derivable resource name) to draft
    # a best-effort, maximally-flagged starting point rather than reporting
    # only a rejection reason. None for a normal, evidence-backed proposal.
    low_confidence_reason: str | None = None

    @property
    def proposal_id(self) -> str:
        """Stable across runs and machines; changes when the proposed identity does."""
        identity = "|".join(
            (self.name, self.create_operation, self.read_operation, self.id_field,
             self.cleanup_operation or "", ",".join(self.reusable_operations),
             self.generated_id_field or "", self.generated_id_kind or "",
             self.low_confidence_reason or "")
        )
        return "fp-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]

    @property
    def confidence(self) -> str:
        if self.low_confidence_reason is not None:
            return "low"
        if self.cleanup_operation is None:
            return "low"
        return "high" if self.not_found_status is not None else "medium"

    @property
    def tier(self) -> str:
        """Which of the two fixes (if any) produced this proposal; drives the
        review-draft header and the extra review-gate messaging."""
        if self.low_confidence_reason is not None:
            return "unreviewed_low_confidence"
        if self.generated_id_field is not None:
            return "vqa_generated_id"
        return "standard"

    @property
    def update_proven(self) -> bool:
        return bool(
            self.update_operation and self.update_field and self.cleanup_operation
            and self.not_found_status is not None and self.update_status and self.read_status
        )

    @property
    def warnings(self) -> tuple[str, ...]:
        found: list[str] = []
        if self.low_confidence_reason is not None:
            found.append(
                f"UNREVIEWED (low confidence): {self.low_confidence_reason} -- this entry is a best-effort "
                "guess only; a human must confirm (or correct) it before it can ever be accepted"
            )
        if self.generated_id_field is not None:
            found.append(
                f"GOVI-GENERATED ID: {self.generated_id_field!r} is client-settable in {self.create_operation}'s "
                "request body, so Govi Testing Engine generates and injects a fresh, obviously-test value for it on every create "
                "and binds read/cleanup to that exact value. Confirm this is safe for the target environment "
                "(and that the generated value cannot collide with real data) before activating."
            )
        if self.cleanup_operation is None:
            found.append("no single DELETE on the item route: cleanup is REVIEW_REQUIRED and the resource would leak records")
        elif self.not_found_status is None:
            found.append("the read operation declares no single 404/410: lifecycle (create-read-delete-absent) is not proposed")
        if self.update_operation and not self.update_proven:
            found.append(f"update operation {self.update_operation} exists but no provable string field was found: no update is proposed")
        return tuple(found)


def _words(value: str) -> str:
    """Normalize camelCase, snake_case, and punctuation for identity matching."""
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def _singular(value: str) -> str:
    if value.endswith("ies") and len(value) > 3:
        return value[:-3] + "y"
    if value.endswith("s") and not value.endswith("ss") and len(value) > 1:
        return value[:-1]
    return value


def _resource_name(collection_path: str) -> str:
    segment = collection_path.rstrip("/").rsplit("/", 1)[-1]
    return _singular(_words(segment))


def resource_name_from_collection(collection_path: str) -> str:
    """Public wrapper for :func:`_resource_name`, for callers outside this
    module (``qa draft-setup``) that need the exact same collection-path ->
    resource-name convention used everywhere else in this file."""
    return _resource_name(collection_path)


def _accepted_id_names(parameter: Parameter, collection: str) -> set[str]:
    """Field names a response/request could use for this route's id.

    Besides an exact field-name match, ``id`` is accepted for conventional
    ``/pet/{petId}`` and ``/orders/{order_id}`` routes.
    """
    route_name = _words(parameter.name)
    resource_name = _resource_name(collection)
    accepted_names = {route_name}
    if route_name in {f"{resource_name}_id", f"{resource_name}id"}:
        accepted_names.add("id")
    return accepted_names


def _response_id_candidates(create: Operation, parameter: Parameter, collection: str) -> set[str]:
    """Required response fields whose name and type match this route's id."""
    accepted_names = _accepted_id_names(parameter, collection)
    matches: set[str] = set()
    for status, response in create.responses.items():
        if status not in {"200", "201"} or response.content_type != "application/json":
            continue
        schema = response.schema
        if not isinstance(schema, dict) or schema.get("type") != "object":
            continue
        properties = schema.get("properties") or {}
        required = schema.get("required") or []
        if not isinstance(properties, dict):
            continue
        for field_name, field_schema in properties.items():
            if (
                field_name in required
                and _words(field_name) in accepted_names
                and isinstance(field_schema, dict)
                and field_schema.get("type") == parameter.schema.get("type")
                and field_schema.get("type") in {"string", "integer"}
            ):
                matches.add(field_name)
    return matches


def _response_id(create: Operation, parameter: Parameter, collection: str) -> str | None:
    """Return one required response ID whose meaning and type match the route.

    Optional IDs and multiple plausible fields remain deliberately
    unsupported -- see :func:`_response_id_rejection_reason` for why a given
    candidate did not qualify.
    """
    matches = _response_id_candidates(create, parameter, collection)
    return next(iter(matches)) if len(matches) == 1 else None


def _client_settable_body_fields(create: Operation, parameter: Parameter, collection: str) -> list[str]:
    """Id-shaped fields the CLIENT (not the server) can set on creation.

    Purely a generic schema check -- it reads only this operation's own
    ``request_body_schema`` and the id-name convention already used for
    response matching (see ``_accepted_id_names``); it knows nothing about
    any particular API.
    """
    accepted_names = _accepted_id_names(parameter, collection)
    body_properties = _json_object_properties(create.request_body_schema)
    return sorted(name for name in body_properties if _words(name) in accepted_names)


def _generated_id_kind(create: Operation, field_name: str, parameter: Parameter) -> str:
    """"integer" or "uuid" -- matches whatever type the create's own request
    body schema declares for this field (falling back to the read path
    parameter's type if the body leaves it unspecified)."""
    body_properties = _json_object_properties(create.request_body_schema)
    field_schema = body_properties.get(field_name)
    declared_type = (
        field_schema.get("type") if isinstance(field_schema, dict) else None
    ) or parameter.schema.get("type")
    return "integer" if declared_type == "integer" else "uuid"


def _response_id_rejection_reason(create: Operation, parameter: Parameter, collection: str) -> str:
    """Explain, in one sentence, why no single confirmed response id was found."""
    accepted_names = _accepted_id_names(parameter, collection)
    matches = _response_id_candidates(create, parameter, collection)
    if len(matches) > 1:
        return (
            f"{create.operation_id}: {len(matches)} required response fields could each be the id "
            f"({', '.join(sorted(matches))}); too ambiguous to pick one without a human deciding"
        )
    client_settable = _client_settable_body_fields(create, parameter, collection)
    if client_settable:
        return (
            f"{create.operation_id}: field {client_settable[0]!r} is accepted in the request body, so the "
            "CLIENT (not the server) can set it on creation. A later GET for that id succeeding does not prove "
            "it is reading back what this create just made -- it could just as easily be reading something that "
            "already existed. No create -> read link is proposed until a human confirms the id is actually "
            "server-generated (or that the spec is wrong to allow the client to set it)."
        )
    return (
        f"{create.operation_id}: no required field named like {'/'.join(sorted(accepted_names))!s} with type "
        f"{parameter.schema.get('type')!r} was found in a 200/201 JSON response, so I can't tell which response "
        f"field {parameter.name!r} is meant to read back"
    )


def _cleanup_operation(
    contract: ContractModel, read: Operation, parameter: Parameter
) -> str | None:
    """Infer cleanup only from one DELETE on the exact item route."""
    matches = []
    for operation in contract.operations:
        if operation.method != "DELETE" or operation.path != read.path:
            continue
        if len(operation.path_parameters) != 1:
            continue
        delete_parameter = operation.path_parameters[0]
        if (
            delete_parameter.required
            and delete_parameter.name == parameter.name
            and delete_parameter.schema.get("type") == parameter.schema.get("type")
        ):
            matches.append(operation.operation_id)
    return matches[0] if len(matches) == 1 else None


def _not_found_status(read: Operation) -> int | None:
    """Use only an explicit, unambiguous item-absence response."""
    matches = [int(status) for status in ("404", "410") if status in read.responses]
    return matches[0] if len(matches) == 1 else None


def _reusable_operations(
    contract: ContractModel, read: Operation, parameter: Parameter
) -> tuple[str, ...]:
    """Return only operations proven to address this exact resource item.

    A proposal must never turn a missing ID into an invented request.  The
    exact item route and its sole, required path parameter are the narrow
    proof we require before offering fixture reuse.  Nested routes (for
    example ``/widgets/{widget_id}/events/{event_id}``) stay unbound because
    they need another resource as well.
    """
    matches = []
    for operation in contract.operations:
        if operation.path != read.path or len(operation.path_parameters) != 1:
            continue
        candidate = operation.path_parameters[0]
        if (
            candidate.required
            and candidate.name == parameter.name
            and candidate.schema.get("type") == parameter.schema.get("type")
        ):
            matches.append(operation.operation_id)
    return tuple(sorted(matches))


UPDATE_VALUE = "vqa-updated"


def _json_object_properties(schema: object) -> dict:
    if isinstance(schema, dict) and schema.get("type") == "object" and isinstance(schema.get("properties"), dict):
        return schema["properties"]
    return {}


def _single_success(operation: Operation) -> int | None:
    statuses = operation.success_statuses
    return int(statuses[0]) if len(statuses) == 1 else None


def _update_proposal(
    contract: ContractModel, read: Operation, parameter: Parameter, id_field: str
) -> tuple[str, str, int, int] | None:
    """(operation, field, update_status, read_status) only when every link is provable."""
    updates = [
        op for op in contract.operations
        if op.method in {"PUT", "PATCH"} and op.path == read.path
        and len(op.path_parameters) == 1
        and op.path_parameters[0].name == parameter.name
        and op.path_parameters[0].schema.get("type") == parameter.schema.get("type")
    ]
    if len(updates) != 1:
        return None
    update = updates[0]
    update_status, read_status = _single_success(update), _single_success(read)
    if update_status is None or read_status is None or update.request_body_content_type != "application/json":
        return None
    read_response = read.responses.get(str(read_status))
    if read_response is None or read_response.content_type != "application/json":
        return None
    readable = _json_object_properties(read_response.schema)
    candidates, required_candidates = [], []
    required = (update.request_body_schema or {}).get("required") or []
    for name, schema in _json_object_properties(update.request_body_schema).items():
        if name in {id_field, parameter.name} or not isinstance(schema, dict):
            continue
        if schema.get("type") != "string" or schema.keys() & {"enum", "pattern", "format", "const"}:
            continue
        if schema.get("readOnly") or int(schema.get("maxLength", 10**6)) < len(UPDATE_VALUE):
            continue
        if int(schema.get("minLength", 0)) > len(UPDATE_VALUE):
            continue
        read_schema = readable.get(name)
        if not isinstance(read_schema, dict) or read_schema.get("type") != "string":
            continue
        candidates.append(name)
        if name in required:
            required_candidates.append(name)
    if len(candidates) == 1:
        chosen = candidates[0]
    elif len(required_candidates) == 1:
        chosen = required_candidates[0]
    else:
        return None  # several plausible fields: never guess which one to change
    return update.operation_id, chosen, update_status, read_status


@dataclass(frozen=True)
class RejectedCandidate:
    """One structurally plausible create -> read link that did not qualify.

    ``suggest_fixtures`` used to discard these silently, so a spec like
    Petstore's (whose ids are client-settable, not server-generated) would
    report "no high-confidence links" with no way to tell why. Every GET
    that looks like an item route -- single required path id, matching
    exactly one POST collection -- ends up either a :class:`FixtureProposal`
    or one of these, with a human-readable reason.
    """

    read_operation: str
    create_operation: str | None
    collection_path: str
    reason: str


@dataclass(frozen=True)
class FixtureSuggestionReport:
    """Everything :func:`suggest_fixtures` considered: kept and rejected."""

    proposals: tuple[FixtureProposal, ...]
    rejections: tuple[RejectedCandidate, ...]


def _build_proposal(
    contract: ContractModel, create: Operation, read: Operation, parameter: Parameter,
    collection: str, name: str, id_field: str, *,
    generated_id_field: str | None = None, generated_id_kind: str | None = None,
    low_confidence_reason: str | None = None,
) -> FixtureProposal:
    """Shared tail for every tier (server-confirmed, GOVI-generated id, or a
    flagged low-confidence guess): cleanup/update/reuse inference never
    depends on how the id field itself was decided."""
    cleanup = _cleanup_operation(contract, read, parameter)
    update = _update_proposal(contract, read, parameter, id_field)
    update_ops = [
        op.operation_id for op in contract.operations
        if op.method in {"PUT", "PATCH"} and op.path == read.path
    ]
    return FixtureProposal(
        name=name,
        create_operation=create.operation_id,
        read_operation=read.operation_id,
        id_field=id_field,
        path_parameter=parameter.name,
        collection_path=collection,
        cleanup_operation=cleanup,
        not_found_status=_not_found_status(read) if cleanup else None,
        update_operation=update[0] if update else (update_ops[0] if len(update_ops) == 1 else None),
        update_field=update[1] if update else None,
        update_status=update[2] if update else None,
        read_status=update[3] if update else None,
        reusable_operations=_reusable_operations(contract, read, parameter),
        generated_id_field=generated_id_field,
        generated_id_kind=generated_id_kind,
        low_confidence_reason=low_confidence_reason,
    )


def _suggest_fixtures_report(contract: ContractModel) -> FixtureSuggestionReport:
    creates: dict[str, list[Operation]] = {}
    for op in contract.operations:
        if op.method == "POST" and not op.path_parameters:
            creates.setdefault(op.path.rstrip("/") or "/", []).append(op)

    candidates: list[FixtureProposal] = []
    rejections: list[RejectedCandidate] = []
    for read in contract.operations:
        if read.method != "GET" or len(read.path_parameters) != 1:
            continue
        parameter = read.path_parameters[0]
        if not parameter.required:
            continue
        suffix = "/{" + parameter.name + "}"
        if not read.path.endswith(suffix):
            continue
        collection = read.path[: -len(suffix)] or "/"
        matching = creates.get(collection, [])
        if not matching:
            continue  # no POST collection at all: not a create-to-read candidate
        if len(matching) != 1:
            rejections.append(RejectedCandidate(
                read_operation=read.operation_id, create_operation=None, collection_path=collection,
                reason=(
                    f"{len(matching)} POST operations create items under {collection!r} "
                    f"({', '.join(sorted(op.operation_id for op in matching))}); can't tell which one "
                    f"{read.operation_id} would read back"
                ),
            ))
            continue
        create = matching[0]
        # The resource name only depends on the collection path, never on
        # whether an id field is confirmed -- check it first so every branch
        # below (confirmed, GOVI-generated, or low-confidence guess) can use
        # it, and so a name that genuinely can't be derived stays a plain
        # rejection (there is no YAML key to draft an entry under).
        name = _resource_name(collection)
        if not name:
            rejections.append(RejectedCandidate(
                read_operation=read.operation_id, create_operation=create.operation_id, collection_path=collection,
                reason=f"could not derive a resource name from path {collection!r}",
            ))
            continue
        if parameter.schema.get("type") not in {"string", "integer"}:
            # Structurally odd (a non-string/int path id), but still enough
            # to draft a flagged, best-effort starting point (Part 2) rather
            # than report only a rejection.
            candidates.append(_build_proposal(
                contract, create, read, parameter, collection, name, parameter.name,
                low_confidence_reason=(
                    f"path parameter {parameter.name!r} has type {parameter.schema.get('type')!r}; only "
                    "string/integer ids are matched against a response field, so this id field is an "
                    "unconfirmed guess"
                ),
            ))
            continue
        id_field = _response_id(create, parameter, collection)
        if id_field is not None:
            # Server-confirmed: exactly one required response field matches
            # this route's id by name, type, and the create's own schema.
            candidates.append(_build_proposal(contract, create, read, parameter, collection, name, id_field))
            continue
        # Part 1: no single server-confirmed response field, but the create's
        # OWN request body schema (read generically, like every other check
        # here -- no operation/field names are hardcoded for any one API)
        # accepts an id-shaped field from the client. Govi Testing Engine will generate and
        # control that exact value itself, so the create -> read link is no
        # longer ambiguous.
        generated_candidates = _client_settable_body_fields(create, parameter, collection)
        if generated_candidates:
            field_name = generated_candidates[0]
            candidates.append(_build_proposal(
                contract, create, read, parameter, collection, name, field_name,
                generated_id_field=field_name,
                generated_id_kind=_generated_id_kind(create, field_name, parameter),
            ))
            continue
        # Part 2 fallback: neither a confirmed response field nor a
        # client-settable one -- draft a best-effort, maximally-flagged guess
        # (the best surviving response candidate, or else the path
        # parameter's own name) instead of only reporting the rejection.
        response_candidates = _response_id_candidates(create, parameter, collection)
        guessed_field = sorted(response_candidates)[0] if response_candidates else parameter.name
        candidates.append(_build_proposal(
            contract, create, read, parameter, collection, name, guessed_field,
            low_confidence_reason=_response_id_rejection_reason(create, parameter, collection),
        ))

    # Multiple proposals for one resource name cannot safely share a fixture.
    counts = {
        name: sum(p.name == name for p in candidates)
        for name in {p.name for p in candidates}
    }
    kept = [p for p in candidates if counts[p.name] == 1]
    for p in candidates:
        if counts[p.name] != 1:
            rejections.append(RejectedCandidate(
                read_operation=p.read_operation, create_operation=p.create_operation, collection_path=p.collection_path,
                reason=(
                    f"resource name {p.name!r} would be shared by {counts[p.name]} different create/read links; "
                    "none of them can safely own that fixture name"
                ),
            ))
    return FixtureSuggestionReport(
        proposals=tuple(sorted(kept, key=lambda p: p.name)),
        rejections=tuple(rejections),
    )


def suggest_fixtures(contract: ContractModel) -> tuple[FixtureProposal, ...]:
    """Infer review-only create, ID, read, cleanup, and lifecycle proposals."""
    return _suggest_fixtures_report(contract).proposals


def build_ai_drafted_proposal(
    contract: ContractModel, *, create_operation_id: str, read_operation_id: str, id_field: str, name: str,
    reasoning: str,
) -> FixtureProposal:
    """Build a :class:`FixtureProposal` for a create/read link an AI model
    resolved (``qa draft-setup``) instead of this module's own deterministic
    checks -- e.g. picking which of several POSTs on one collection is the
    real create, or which response field a GET's path id actually matches.

    Cleanup/update/reuse inference is the exact same contract-only check
    every other tier gets (:func:`_build_proposal`'s shared tail): an AI
    guess about *identity* changes nothing about what the contract itself
    proves about cleanup safety.

    The result is deliberately always ``tier == "unreviewed_low_confidence"``
    (``low_confidence_reason`` is always set) -- an AI guess, however good,
    gets no more trust than this module's own lowest-confidence tier. It is
    therefore refused by ``qa review-fixtures --accept`` exactly like any
    other low-confidence proposal, and reaches ``resources.yaml`` only if a
    human copies it there by hand after review.
    """
    read = contract.get(read_operation_id)
    create = contract.get(create_operation_id)
    if len(read.path_parameters) != 1 or not read.path_parameters[0].required:
        raise ValueError(f"{read_operation_id} does not have exactly one required path parameter")
    parameter = read.path_parameters[0]
    collection = read.path[: -(len(parameter.name) + 2)] or "/"
    if not read.path.endswith("/{" + parameter.name + "}"):
        raise ValueError(f"{read_operation_id} is not a single-id item route")
    return _build_proposal(
        contract, create, read, parameter, collection, name, id_field,
        low_confidence_reason=f"AI-DRAFTED: {reasoning}",
    )


def suggest_fixtures_report(contract: ContractModel) -> FixtureSuggestionReport:
    """Like :func:`suggest_fixtures`, but also explains every rejected candidate."""
    return _suggest_fixtures_report(contract)


def fixture_document(proposals: tuple[FixtureProposal, ...]) -> dict:
    """The resources/fixtures/bind entries for these proposals (the single
    source for both the review draft and an explicit acceptance)."""
    document: dict = {"resources": {}, "fixtures": {}, "bind": {}}
    for proposal in proposals:
        name = proposal.name
        field = proposal.path_parameter
        resource = {
            "created_by": [proposal.create_operation],
            "id": f"$.{proposal.id_field}",
            "read": {"operation": proposal.read_operation, "path": {field: "{id}"}},
            "cleanup": {
                "operation": proposal.cleanup_operation or "REVIEW_REQUIRED",
                "path": {field: "{id}"},
            },
        }
        if proposal.generated_id_field is not None:
            # Part 1: Govi Testing Engine itself generates and injects this request-body
            # field's value on every create -- see execution/fixtures.py's
            # FixtureBuilder, which reads this exact `generated_id` block.
            resource["generated_id"] = {
                "field": proposal.generated_id_field,
                "kind": proposal.generated_id_kind,
            }
        if proposal.cleanup_operation and proposal.not_found_status is not None:
            lifecycle: dict = {"not_found_status": proposal.not_found_status}
            if proposal.update_proven:
                lifecycle["update"] = {
                    "operation": proposal.update_operation,
                    "path": {field: "{id}"},
                    "body": {proposal.update_field: UPDATE_VALUE},
                    "expect": {"status": proposal.update_status},
                }
                lifecycle["final_expect"] = {
                    "status": proposal.read_status,
                    "body": {proposal.update_field: UPDATE_VALUE},
                }
            resource["lifecycle"] = lifecycle
        document["resources"][name] = resource
        document["fixtures"][name] = [proposal.create_operation]
        # The exact item route proof applies equally to GET, DELETE, and a
        # reviewed PUT/PATCH on that route.  Binding each of them lets their
        # baselines reuse the created ID instead of emitting invalid calls.
        for operation_id in proposal.reusable_operations or (proposal.read_operation,):
            document["bind"][operation_id] = {f"path.{field}": name}
    return document


def render_fixture_draft(proposals: tuple[FixtureProposal, ...]) -> str:
    """Emit a human-review file which is never loaded or activated automatically."""
    document = fixture_document(proposals)
    header = (
        "# Govi Testing Engine offline fixture proposal. This file is never loaded automatically.\n"
        "# Every link is backed by POST collection -> required response ID -> GET item path ID.\n"
        "# Cleanup is suggested only for one matching DELETE item route; lifecycle is suggested\n"
        "# only when that cleanup exists and GET explicitly declares one 404/410 response.\n"
        "# REVIEW REQUIRED: verify create inputs, ID behavior, auth, deletion safety, and the\n"
        "# target environment before copying selected entries into resources.yaml.\n"
        "# This proposal is never loaded or activated automatically.\n"
    )
    for proposal in proposals:
        tier_label = {
            "vqa_generated_id": " [GOVI-GENERATED ID]",
            "unreviewed_low_confidence": " [UNREVIEWED -- LOW CONFIDENCE]",
            "standard": "",
        }[proposal.tier]
        header += (
            f"# {proposal.name}: proposal {proposal.proposal_id}, "
            f"confidence {proposal.confidence}{tier_label}\n"
        )
        for warning in proposal.warnings:
            header += f"#   warning: {warning}\n"
    return header + yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
