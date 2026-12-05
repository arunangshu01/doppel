import asyncio
import json
import uuid
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse

SIMULATION_PARAMS = {'_delay_ms', '_status', '_empty'}


async def simulate(request, delay_ms, status):
    if delay_ms:
        budget = request.scope['doppel_store']
        active = budget.simulation_requests
        if active >= 4:
            raise HTTPException(429, 'Simulated delay capacity reached. Retry shortly.', headers={'Retry-After': '1'})
        budget.simulation_requests = active + 1
        try:
            await asyncio.sleep(delay_ms / 1000)
        finally:
            budget.simulation_requests -= 1
    if status != '200':
        return JSONResponse({'detail': f'Simulated HTTP {status} response', 'simulated': True}, status_code=int(status),
                            headers={'X-Doppel-Simulated': 'true'})


def check_field(name, spec, value, data):
    type_ = spec.type
    if type_ == 'bool':
        if not isinstance(value, bool):
            raise HTTPException(422, f'Field {name} must be a boolean')
        return value
    if type_ == 'int':
        if not isinstance(value, int) or isinstance(value, bool):
            raise HTTPException(422, f'Field {name} must be an integer')
        low, high = spec.numeric_bounds() if (spec.min is not None or spec.max is not None) else (None, None)
        if low is not None and not low <= value <= high:
            raise HTTPException(422, f'Field {name} must be between {low} and {high}')
        return value
    if type_ in {'float', 'money'}:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise HTTPException(422, f'Field {name} must be a number')
        if type_ == 'money' and (value < 0 or round(value, 2) != value):
            raise HTTPException(422, f'Field {name} must be a non-negative whole-cent amount')
        if spec.min is not None or spec.max is not None:
            low, high = spec.numeric_bounds()
            if not low <= value <= high:
                raise HTTPException(422, f'Field {name} must be between {low} and {high}')
        return value
    if type_ == 'enum':
        if value not in spec.values:
            raise HTTPException(422, f'Field {name} must be one of the enum values')
        return value
    if type_ == 'ref':
        target_resource, target_field = spec.target.split('.')
        values = {row[target_field] for row in data[target_resource]}
        if value not in values:
            raise HTTPException(422, f'Field {name} must reference an existing {spec.target} value')
        return value
    if not isinstance(value, str):
        raise HTTPException(422, f'Field {name} must be a string')
    if type_ == 'uuid':
        try:
            uuid.UUID(value)
        except (ValueError, AttributeError):
            raise HTTPException(422, f'Field {name} must be a UUID string')
    if type_ in {'date', 'datetime'}:
        try:
            parsed = (date.fromisoformat if type_ == 'date' else datetime.fromisoformat)(value)
        except ValueError:
            raise HTTPException(422, f'Field {name} must be an ISO {type_} string')
        if spec.start is not None or spec.end is not None:
            low, high = spec.date_bounds()
            if not low <= parsed <= high:
                raise HTTPException(422, f'Field {name} must be between {low.isoformat()} and {high.isoformat()}')
    return value


def validate_row(fields, body, data):
    if not isinstance(body, dict):
        raise HTTPException(422, 'Row body must be a JSON object')
    unknown = [key for key in body if key not in fields]
    if unknown:
        raise HTTPException(422, f'Unknown fields: {", ".join(sorted(unknown))}')
    missing = [key for key in fields if key != 'id' and key not in body]
    if missing:
        raise HTTPException(422, f'Missing fields: {", ".join(sorted(missing))}')
    return {key: check_field(key, fields[key], body[key], data) for key in fields if key != 'id'}


def reject_simulation(request):
    present = SIMULATION_PARAMS & set(request.query_params)
    if present:
        raise HTTPException(422, 'Response simulation parameters apply to reads only')


def resource_router(name, rows, fields, data=None, writable=False):
    routes = APIRouter(tags=[name])

    @routes.get(f"/{name}", name=f"list_{name}")
    async def list_rows(request: Request, page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=1000),
                        sort: str | None = None, order: Literal["asc", "desc"] = "asc",
                        delay_ms: int = Query(0, ge=0, le=3000, alias='_delay_ms'),
                        status: Literal['200', '400', '401', '403', '404', '429', '500', '503'] = Query('200', alias='_status'),
                        empty: bool = Query(False, alias='_empty')):
        filters = [(key, value) for key, value in request.query_params.multi_items()
                   if key not in {"page", "limit", "sort", "order", '_delay_ms', '_status', '_empty'}]
        if any(key not in fields for key, _ in filters) or (sort is not None and sort not in fields):
            raise HTTPException(400, "Unknown filter or sort field")
        simulated = await simulate(request, delay_ms, status)
        if simulated is not None:
            return simulated
        result = [] if empty else rows
        for key, value in filters:
            result = [row for row in result if (json.dumps(row[key]) if isinstance(row[key], bool) else str(row[key])) == value]
        if sort:
            result = sorted(result, key=lambda row: row[sort], reverse=order == "desc")
        start = (page - 1) * limit
        return {"data": result[start:start + limit], "total": len(result), "page": page, "limit": limit}

    @routes.get(f"/{name}/{{id}}", name=f"get_{name}")
    async def get_row(request: Request, id: str,
                      delay_ms: int = Query(0, ge=0, le=3000, alias='_delay_ms'),
                      status: Literal['200', '400', '401', '403', '404', '429', '500', '503'] = Query('200', alias='_status')):
        simulated = await simulate(request, delay_ms, status)
        if simulated is not None:
            return simulated
        for row in rows:
            if row["id"] == id:
                return row
        raise HTTPException(404, "Record not found")

    if writable:
        @routes.post(f"/{name}", status_code=201, name=f"create_{name}")
        async def create_row(request: Request, body: dict = Body(...)):
            reject_simulation(request)
            if 'id' in body:
                raise HTTPException(422, 'Field id is generated by the API and must not be supplied')
            row = {'id': str(uuid.uuid4()), **validate_row(fields, body, data)}
            rows.append(row)
            return row

        @routes.put(f"/{name}/{{id}}", name=f"replace_{name}")
        async def replace_row(request: Request, id: str, body: dict = Body(...)):
            reject_simulation(request)
            if 'id' in body and body['id'] != id:
                raise HTTPException(422, 'Field id must match the resource path')
            index = next((i for i, row in enumerate(rows) if row['id'] == id), None)
            if index is None:
                raise HTTPException(404, 'Record not found')
            rows[index] = {'id': id, **validate_row(fields, body, data)}
            return rows[index]

        @routes.delete(f"/{name}/{{id}}", name=f"delete_{name}")
        async def delete_row(request: Request, id: str):
            reject_simulation(request)
            index = next((i for i, row in enumerate(rows) if row['id'] == id), None)
            if index is None:
                raise HTTPException(404, 'Record not found')
            return rows.pop(index)

    return routes
