"""`qa draft-setup`'s domain logic: collect what the deterministic
`plan/fixture_proposals.py` pass could not resolve, validate the model's
answers at the same deterministic boundary every other AI output in this
engine goes through, and render the result as review-only draft text.

Nothing here writes `resources.yaml` or `qa.yaml` directly -- see
`cli.py`'s `_cmd_draft_setup` for the file I/O, and `fixture_review.py` /
`quickstart.py` for the only code paths that ever touch the real files.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

import yaml

from ..contract.model import ContractModel, Operation
from ..plan.fixture_proposals import (
    FixtureProposal,
    FixtureSuggestionReport,
    build_ai_drafted_proposal,
    fixture_document,
    resource_name_from_collection,
)
from .context import scrub_secrets
from .resources_schema import ResourcesDraftResponse
from .resources_types import (
    AIResolvedAuth,
    AIResolvedFixture,
    AuthRequirement,
    DeclinedAuth,
    DeclinedFixture,
    FixtureCandidate,
)

_HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")

# The same narrow set `contract/loader.py`'s `_resolve_auth_headers` already
# resolves on its own -- an operation using one of these needs no AI opinion
# at all, only the deterministic shape hint below.
_RESOLVED_SHAPE_HINT = {
    ("http", "bearer"): lambda header: f"{header}: Bearer ${{secret:API_TOKEN}}",
    ("http", "basic"): lambda header: f"{header}: Basic ${{secret:BASIC_AUTH}}",
}


# -- collecting what the deterministic pass left unresolved -----------------


def collect_fixture_candidates(contract: ContractModel, report: FixtureSuggestionReport) -> list[FixtureCandidate]:
    """Every ``unreviewed_low_confidence`` proposal (one create, an
    unconfirmed id field) and every rejection whose only problem was which of
    several POSTs on one collection is the real create -- the two shapes a
    model has enough structure to take a real guess at. Everything else
    (no derivable resource name, a name shared by several structurally valid
    links) is left out: no schema evidence would let a guess here be
    anything but a coin flip."""
    candidates: list[FixtureCandidate] = []
    for proposal in report.proposals:
        if proposal.tier != "unreviewed_low_confidence":
            continue
        candidates.append(FixtureCandidate(
            identifier=proposal.proposal_id,
            kind="low_confidence",
            name=proposal.name,
            read_operation=proposal.read_operation,
            path_parameter=proposal.path_parameter,
            collection_path=proposal.collection_path,
            candidate_creates=(proposal.create_operation,),
            current_guess_id_field=proposal.id_field,
            reason=proposal.low_confidence_reason or "",
        ))

    posts_by_collection: dict[str, tuple[str, ...]] = {}
    for op in contract.operations:
        if op.method == "POST" and not op.path_parameters:
            key = op.path.rstrip("/") or "/"
            posts_by_collection[key] = posts_by_collection.get(key, ()) + (op.operation_id,)

    for index, rejection in enumerate(report.rejections):
        if rejection.create_operation is not None:
            continue  # not the "which create" ambiguity -- e.g. a shared-name conflict
        creates = tuple(sorted(posts_by_collection.get(rejection.collection_path, ())))
        if len(creates) < 2:
            continue
        name = resource_name_from_collection(rejection.collection_path)
        if not name:
            continue
        read = contract.get(rejection.read_operation)
        if len(read.path_parameters) != 1:
            continue
        candidates.append(FixtureCandidate(
            identifier=f"amb-{index}",
            kind="ambiguous_create",
            name=name,
            read_operation=rejection.read_operation,
            path_parameter=read.path_parameters[0].name,
            collection_path=rejection.collection_path,
            candidate_creates=creates,
            current_guess_id_field=None,
            reason=rejection.reason,
        ))
    return candidates


def _effective_security_by_operation(document: dict[str, Any]) -> dict[str, list[dict[str, list[str]]]]:
    global_security = document.get("security") or []
    out: dict[str, list[dict[str, list[str]]]] = {}
    for item in (document.get("paths") or {}).values():
        if not isinstance(item, dict):
            continue
        for method, op in item.items():
            if method.lower() not in _HTTP_METHODS or not isinstance(op, dict):
                continue
            op_id = op.get("operationId")
            if not isinstance(op_id, str):
                continue
            effective = op["security"] if "security" in op else global_security
            out[op_id] = effective if isinstance(effective, list) else []
    return out


def deterministic_header_hints(contract: ContractModel, document: dict[str, Any]) -> list[str]:
    """Header hint lines for operations the engine's OWN `auth_headers`
    resolution already names a header for -- no AI guess needed, just a
    scheme-type-appropriate shape instead of qa new's generic Bearer example."""
    schemes = ((document.get("components") or {}).get("securitySchemes")) or {}
    effective = _effective_security_by_operation(document)
    hints: dict[str, str] = {}
    for op in contract.operations:
        if not op.auth_headers:
            continue
        requirement = effective.get(op.operation_id) or []
        scheme_defs = requirement[0] if len(requirement) == 1 else {}
        for header in op.auth_headers:
            if header in hints:
                continue
            shape = None
            for scheme_name in scheme_defs:
                scheme = schemes.get(scheme_name) or {}
                stype = scheme.get("type")
                maker = _RESOLVED_SHAPE_HINT.get((stype, str(scheme.get("scheme", "")).lower()))
                if maker is not None:
                    shape = maker(header)
                    break
                if stype == "apiKey":
                    shape = f"{header}: ${{secret:API_KEY}}"
                    break
            hints[header] = shape or f"{header}: ${{secret:API_TOKEN}}"
    return [hints[h] for h in sorted(hints)]


def collect_unresolved_auth(contract: ContractModel, document: dict[str, Any]) -> list[AuthRequirement]:
    """Every exactly-one, non-optional security requirement that did NOT
    resolve to a header this engine can already manipulate -- oauth2,
    openIdConnect, an apiKey in query/cookie, or an unsupported http scheme.
    OR'd alternatives (more than one requirement) are left out: confirming a
    header for only one alternative proves nothing about the others."""
    schemes = ((document.get("components") or {}).get("securitySchemes")) or {}
    effective = _effective_security_by_operation(document)
    buckets: dict[tuple[str, ...], dict[str, Any]] = {}
    for op in contract.operations:
        if op.auth_headers:
            continue
        requirement = effective.get(op.operation_id) or []
        if len(requirement) != 1 or not requirement[0]:
            continue
        key = tuple(sorted(requirement[0]))
        bucket = buckets.setdefault(key, {"schemes": {}, "operations": []})
        bucket["operations"].append(op.operation_id)
        for scheme_name in key:
            bucket["schemes"][scheme_name] = schemes.get(scheme_name) or {}
    out: list[AuthRequirement] = []
    for index, key in enumerate(sorted(buckets)):
        bucket = buckets[key]
        out.append(AuthRequirement(
            identifier=f"auth-{index}",
            scheme_names=key,
            schemes=bucket["schemes"],
            operation_ids=tuple(sorted(set(bucket["operations"]))),
        ))
    return out


# -- validating the model's answers at the same boundary a human's YAML goes through --


def _object_properties(schema: Any) -> dict:
    if isinstance(schema, dict) and schema.get("type") == "object" and isinstance(schema.get("properties"), dict):
        return schema["properties"]
    return {}


# The JSON Schema `type`s that make sense as a resource identifier. An
# object or array here would silently break `$.field`-style binding once a
# human copies the draft into resources.yaml -- reject it the same as a
# field that is not a property at all, never accept it on name alone.
_PLAUSIBLE_ID_TYPES = {"string", "integer", "number"}


def _implausible_id_field_reason(create: Operation, id_field: str) -> Optional[str]:
    """None when id_field is both a real property of create's own request
    body or 2xx JSON response schema AND typed as something that can
    actually identify a resource. Otherwise a human-readable reason the
    model's answer is implausible."""
    wrong_type: Optional[str] = None
    schemas = (create.request_body_schema,) + tuple(
        response.schema for status, response in create.responses.items()
        if status.startswith("2") and response.content_type == "application/json"
    )
    for schema in schemas:
        properties = _object_properties(schema)
        if id_field not in properties:
            continue
        field_schema = properties[id_field]
        field_type = field_schema.get("type") if isinstance(field_schema, dict) else None
        if field_type in _PLAUSIBLE_ID_TYPES:
            return None
        wrong_type = field_type or "unknown/unspecified"
    if wrong_type is not None:
        return f"id_field {id_field!r} is typed {wrong_type!r} in {create.operation_id}'s schema -- not usable as a resource identifier"
    return f"id_field {id_field!r} is not a property of {create.operation_id}'s own request body or response schema"


def validate_fixture_resolutions(
    contract: ContractModel, candidates: list[FixtureCandidate], response: ResourcesDraftResponse,
) -> tuple[list[AIResolvedFixture], list[DeclinedFixture]]:
    """Reject, never crash on, anything the model answers that was not one
    of the candidates it was actually offered, or that does not name a real
    operationId/field already present in the contract -- the same "no
    special trust" boundary every other AI output in this engine enforces."""
    by_id = {c.identifier: c for c in candidates}
    duplicate_counts: dict[str, int] = {}
    for item in response.fixture_resolutions:
        duplicate_counts[item.identifier] = duplicate_counts.get(item.identifier, 0) + 1
    accepted: list[AIResolvedFixture] = []
    declined: list[DeclinedFixture] = []
    seen: set[str] = set()
    for item in response.fixture_resolutions:
        candidate = by_id.get(item.identifier)
        if candidate is None or item.identifier in seen:
            continue
        seen.add(item.identifier)
        # The model answered the same candidate more than once in a single
        # response -- an internally inconsistent answer, not a genuine
        # resolution. Decline rather than silently pick whichever entry
        # happened to come first, which could make an unresolved ambiguity
        # LOOK resolved based on an arbitrary ordering.
        if duplicate_counts[item.identifier] > 1:
            declined.append(DeclinedFixture(
                candidate=candidate,
                reasoning=f"the model answered this candidate {duplicate_counts[item.identifier]} times in one response -- treating as unresolved",
            ))
            continue
        if not item.resolvable:
            declined.append(DeclinedFixture(candidate=candidate, reasoning=item.reasoning))
            continue
        try:
            create_op_id = item.create_operation
            read_op_id = item.read_operation or candidate.read_operation
            id_field = item.id_field
            if not create_op_id or not id_field:
                raise ValueError("a resolvable answer must include create_operation and id_field")
            if create_op_id not in candidate.candidate_creates:
                raise ValueError(f"create_operation {create_op_id!r} was not one of the operations offered")
            if read_op_id != candidate.read_operation:
                raise ValueError(f"read_operation must stay {candidate.read_operation!r}")
            if not contract.has(create_op_id):
                raise ValueError(f"unknown operationId {create_op_id!r}")
            id_field_problem = _implausible_id_field_reason(contract.get(create_op_id), id_field)
            if id_field_problem:
                raise ValueError(id_field_problem)
            proposal = build_ai_drafted_proposal(
                contract, create_operation_id=create_op_id, read_operation_id=read_op_id, id_field=id_field,
                name=candidate.name, reasoning=item.reasoning,
            )
        except (KeyError, ValueError) as exc:
            declined.append(DeclinedFixture(candidate=candidate, reasoning=f"the model's answer was rejected: {exc}"))
            continue
        accepted.append(AIResolvedFixture(candidate=candidate, proposal=proposal, reasoning=item.reasoning))
    for candidate in candidates:
        if candidate.identifier not in seen:
            declined.append(DeclinedFixture(candidate=candidate, reasoning="the model did not address this candidate"))
    return accepted, declined


def validate_auth_suggestions(
    requirements: list[AuthRequirement], response: ResourcesDraftResponse,
) -> tuple[list[AIResolvedAuth], list[DeclinedAuth]]:
    by_id = {r.identifier: r for r in requirements}
    duplicate_counts: dict[str, int] = {}
    for item in response.auth_header_suggestions:
        duplicate_counts[item.identifier] = duplicate_counts.get(item.identifier, 0) + 1
    accepted: list[AIResolvedAuth] = []
    declined: list[DeclinedAuth] = []
    seen: set[str] = set()
    for item in response.auth_header_suggestions:
        requirement = by_id.get(item.identifier)
        if requirement is None or item.identifier in seen:
            continue
        seen.add(item.identifier)
        if duplicate_counts[item.identifier] > 1:
            declined.append(DeclinedAuth(
                requirement=requirement,
                reasoning=f"the model answered this requirement {duplicate_counts[item.identifier]} times in one response -- treating as unresolved",
            ))
            continue
        if not item.resolvable or not item.header_name:
            declined.append(DeclinedAuth(requirement=requirement, reasoning=item.reasoning))
            continue
        # Defense in depth: the model is instructed never to invent a secret
        # value, but nothing about a real credential is sent to it either --
        # scrub the shape hint the same way any other model output is before
        # it is ever written to disk.
        header_name = scrub_secrets(item.header_name).strip()
        shape_hint = scrub_secrets(item.shape_hint or "").strip() or f"{header_name}: <value>"
        if not header_name:
            declined.append(DeclinedAuth(requirement=requirement, reasoning="the model's header name was empty after scrubbing"))
            continue
        accepted.append(AIResolvedAuth(requirement=requirement, header_name=header_name, shape_hint=shape_hint, reasoning=item.reasoning))
    for requirement in requirements:
        if requirement.identifier not in seen:
            declined.append(DeclinedAuth(requirement=requirement, reasoning="the model did not address this requirement"))
    return accepted, declined


def _scrub_strings(node: Any) -> Any:
    """Recursively scrub_secrets() every string value in a plain
    dict/list/str structure -- used to sanitize the raw model response
    before it is ever written to disk for audit, the same defensive
    scrubbing `validate_auth_suggestions` already applies to the one field
    that is actually used."""
    if isinstance(node, dict):
        return {key: _scrub_strings(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_scrub_strings(item) for item in node]
    if isinstance(node, str):
        return scrub_secrets(node)
    return node


def dump_raw_response_scrubbed(response: ResourcesDraftResponse) -> str:
    """The model's verbatim answer (scrubbed the same way every other AI
    output in this engine is before touching disk), as pretty JSON -- a pure
    audit trail for a human who wants to see exactly what the model said,
    never read back by any code path here. Written alongside
    resources.proposed.yaml by `cli.py`'s `_cmd_draft_setup`; the validated,
    accepted/declined view is still the only thing any other command acts
    on."""
    return json.dumps(_scrub_strings(response.model_dump()), indent=2, sort_keys=False) + "\n"


# -- rendering the (always review-only) draft output -------------------------


@dataclass
class ResourcesDraft:
    deterministic_proposals: tuple[FixtureProposal, ...]
    deterministic_rejections: tuple
    ai_resolved: list[AIResolvedFixture]
    ai_declined_fixtures: list[DeclinedFixture]
    ai_resolved_auth: list[AIResolvedAuth]
    ai_declined_auth: list[DeclinedAuth]
    model: Optional[str]  # None when no model call was made (nothing to resolve)


def _unique_name(name: str, used: set[str]) -> str:
    if name not in used:
        used.add(name)
        return name
    n = 2
    while f"{name}__ai{n}" in used:
        n += 1
    candidate = f"{name}__ai{n}"
    used.add(candidate)
    return candidate


def render_ai_fixture_section(draft: ResourcesDraft) -> str:
    """The AI-resolved entries, in the same resources/fixtures/bind shape
    `fixture_document()` already produces for the deterministic pass, but
    tagged `[AI-DRAFTED]` -- visually distinct from `[GOVI-GENERATED ID]` /
    `[UNREVIEWED]` -- and ALWAYS additionally carrying the
    `unreviewed_low_confidence` tier underneath (see
    `build_ai_drafted_proposal`), so `qa review-fixtures --accept` refuses
    them exactly like any other low-confidence proposal. The only way one of
    these reaches a real `resources.yaml` is a human copying it there by
    hand, after reading the reasoning and the original ambiguity."""
    if not draft.ai_resolved:
        return ""
    used_names: set[str] = {p.name for p in draft.deterministic_proposals}
    header = (
        "\n# ---------------------------------------------------------------------------\n"
        "# AI-DRAFTED resolutions: ambiguities the offline pass above could not resolve,\n"
        "# where a model proposed a specific answer after reading the operations' own\n"
        "# JSON Schema. These are NEVER more trusted than the UNREVIEWED tier above --\n"
        "# `qa review-fixtures --accept` refuses every entry below, the same as any\n"
        "# other low-confidence proposal. Read the reasoning, check it against the\n"
        "# actual API, and hand-copy only what you have verified into resources.yaml.\n"
        "# ---------------------------------------------------------------------------\n"
    )
    document: dict = {"resources": {}, "fixtures": {}, "bind": {}}
    for item in draft.ai_resolved:
        proposal = item.proposal
        display_name = _unique_name(proposal.name, used_names)
        header += (
            f"# {display_name}: AI-DRAFTED candidate {proposal.proposal_id}, "
            f"confidence {proposal.confidence} [AI-DRAFTED: {item.reasoning}]\n"
        )
        header += f"#   originally unresolved because: {item.candidate.reason}\n"
        for warning in proposal.warnings:
            header += f"#   warning: {warning}\n"
        entry_doc = fixture_document((proposal,))
        document["resources"][display_name] = entry_doc["resources"][proposal.name]
        document["fixtures"][display_name] = entry_doc["fixtures"][proposal.name]
        for operation_id, binding in entry_doc["bind"].items():
            renamed = {field: (display_name if value == proposal.name else value) for field, value in binding.items()}
            document["bind"][operation_id] = {**document["bind"].get(operation_id, {}), **renamed}
    return header + yaml.safe_dump(document, sort_keys=False, allow_unicode=True)


def render_still_unresolved(draft: ResourcesDraft) -> str:
    """A trailing, comment-only record of every candidate (fixture or auth)
    nobody -- not the deterministic pass, not the model -- could resolve, so
    a human reviewing the draft knows exactly what still needs a decision
    made from scratch, rather than silently vanishing from the file."""
    lines: list[str] = []
    if draft.ai_declined_fixtures:
        lines.append("\n# Still unresolved after AI review -- needs a human decision from scratch:")
        for item in draft.ai_declined_fixtures:
            lines.append(f"#   fixture {item.candidate.name!r} ({item.candidate.identifier}): {item.reasoning}")
    if draft.ai_declined_auth:
        lines.append("\n# Authentication still unresolved after AI review -- needs a human decision:")
        for item in draft.ai_declined_auth:
            lines.append(f"#   {', '.join(item.requirement.scheme_names)} ({item.requirement.identifier}): {item.reasoning}")
    return "\n".join(lines) + ("\n" if lines else "")
