"""A local stand-in for the public Swagger Petstore (never contacted from tests).

It keeps the real service's quirks that matter to resource lifecycles:
a POST /pet without an id gets a huge generated int64 id; a missing pet or
order is a JSON 404; DELETE /pet/{id} answers 200 with an empty body; an
order id is taken from the request when supplied and generated otherwise.
The faults below turn it into a leaky target for the integrity gate.
"""

from __future__ import annotations

import itertools
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

app = FastAPI(title="Fake Petstore")

pets: dict[int, dict[str, Any]] = {}
orders: dict[int, dict[str, Any]] = {}
users: dict[str, dict[str, Any]] = {}
faults = {"ignore_delete": False, "readable_after_delete": False, "omit_create_id": False}
_deleted_pets: dict[int, dict[str, Any]] = {}
_deleted_orders: dict[int, dict[str, Any]] = {}
_counter = itertools.count(1)
_BIG = 9223372036854770000


def reset_state() -> None:
    for store in (pets, orders, users, _deleted_pets, _deleted_orders):
        store.clear()
    faults.update(ignore_delete=False, readable_after_delete=False, omit_create_id=False)


def _error(status: int, message: str, kind: str = "error") -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": 1 if status == 404 else status, "type": kind, "message": message})


def _int_id(raw: str) -> int | None:
    try:
        return int(raw)
    except ValueError:
        return None


async def _json_object(request: Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


# -- pets ---------------------------------------------------------------

@app.post("/v2/pet")
async def add_pet(request: Request):
    body = await _json_object(request)
    if body is None:
        return _error(405, "Invalid input")
    pet = dict(body)
    if not isinstance(pet.get("id"), int):
        pet["id"] = _BIG + next(_counter)
    pets[pet["id"]] = pet
    if faults["omit_create_id"]:
        return {k: v for k, v in pet.items() if k != "id"}
    return pet


@app.put("/v2/pet")
async def update_pet(request: Request):
    body = await _json_object(request)
    if body is None or not isinstance(body.get("id"), int):
        return _error(400, "Invalid ID supplied")
    if body["id"] not in pets:
        return _error(404, "Pet not found")
    pets[body["id"]] = dict(body)
    return pets[body["id"]]


@app.get("/v2/pet/findByStatus")
async def find_by_status(status: str = "available"):
    wanted = set(status.split(","))
    return [p for p in pets.values() if p.get("status") in wanted]


@app.get("/v2/pet/findByTags")
async def find_by_tags(tags: str = ""):
    wanted = set(tags.split(","))
    return [p for p in pets.values() if wanted & {t.get("name") for t in p.get("tags", []) if isinstance(t, dict)}]


@app.get("/v2/pet/{pet_id}")
async def get_pet(pet_id: str):
    key = _int_id(pet_id)
    if key is None:
        return _error(404, "java.lang.NumberFormatException", "unknown")
    if key in pets:
        return pets[key]
    if faults["readable_after_delete"] and key in _deleted_pets:
        return _deleted_pets[key]
    return _error(404, "Pet not found")


@app.post("/v2/pet/{pet_id}")
async def update_pet_with_form(pet_id: str):
    key = _int_id(pet_id)
    if key is None or key not in pets:
        return _error(405, "Invalid input")
    return Response(status_code=200)


@app.post("/v2/pet/{pet_id}/uploadImage")
async def upload_image(pet_id: str):
    key = _int_id(pet_id)
    if key is None or key not in pets:
        return _error(404, "Pet not found")
    return {"code": 200, "type": "unknown", "message": "File uploaded"}


@app.delete("/v2/pet/{pet_id}")
async def delete_pet(pet_id: str):
    key = _int_id(pet_id)
    if key is None or key not in pets:
        return Response(status_code=404)
    if not faults["ignore_delete"]:
        _deleted_pets[key] = pets.pop(key)
    return Response(status_code=200)


# -- store --------------------------------------------------------------

@app.get("/v2/store/inventory")
async def inventory():
    counts: dict[str, int] = {}
    for pet in pets.values():
        counts[pet.get("status", "unknown")] = counts.get(pet.get("status", "unknown"), 0) + 1
    return counts


@app.post("/v2/store/order")
async def place_order(request: Request):
    body = await _json_object(request)
    if body is None:
        return _error(400, "Invalid Order")
    order = dict(body)
    if not isinstance(order.get("id"), int):
        order["id"] = next(_counter)
    orders[order["id"]] = order
    return order


@app.get("/v2/store/order/{order_id}")
async def get_order(order_id: str):
    key = _int_id(order_id)
    if key is None:
        return _error(404, "java.lang.NumberFormatException", "unknown")
    if key in orders:
        return orders[key]
    if faults["readable_after_delete"] and key in _deleted_orders:
        return _deleted_orders[key]
    return _error(404, "Order not found")


@app.delete("/v2/store/order/{order_id}")
async def delete_order(order_id: str):
    key = _int_id(order_id)
    if key is None or key not in orders:
        return _error(404, "Order Not Found")
    if not faults["ignore_delete"]:
        _deleted_orders[key] = orders.pop(key)
    return Response(status_code=200)


# -- users (kept minimal: the project owns no user resource) -------------

@app.post("/v2/user")
async def create_user(request: Request):
    body = await _json_object(request) or {}
    users[str(body.get("username"))] = body
    return Response(status_code=200)


@app.get("/v2/user/login")
async def login():
    return Response(content="logged in", media_type="text/plain")


@app.get("/v2/user/logout")
async def logout():
    return Response(status_code=200)


@app.get("/v2/user/{username}")
async def get_user(username: str):
    return users.get(username) or _error(404, "User not found")
