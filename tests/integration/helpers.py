"""
Shared test helpers and row-mapping interceptors for integration tests.
"""

from unittest.mock import patch

from app.api.v1.services import (
    appointment_service,
    customer_service,
    procedure_service,
    professional_service,
)
from tests.conftest import (
    setup_org_with_owner,
    unique_email,
    unique_name,
)


async def search_appointment_as_dict(id: int):
    result = await appointment_service.search_appointment_by_id(id)
    return dict(result) if result is not None else None


async def search_procedure_as_dict(id: int):
    result = await procedure_service.search_procedure_by_id(id)
    return dict(result) if result is not None else None


async def search_professional_as_dict(id: int):
    result = await professional_service.search_professional_by_id(id)
    return dict(result) if result is not None else None


async def search_customer_as_dict(id: int):
    result = await customer_service.search_customer_by_id(id)
    return dict(result) if result is not None else None


async def setup_appointment_prerequisites(client, root_headers: dict) -> dict:
    """Creates Org, Owner, Professional, Procedure, Customer, and Working Hours."""
    data = await setup_org_with_owner(client, root_headers)
    org_id = data["org"]["id"]
    owner_headers = data["owner_headers"]
    owner_id = data["owner"]["id"]

    prof_resp = await client.post(
        "/v1/professionals",
        json={
            "organization_id": org_id,
            "user_id": owner_id,
            "name": unique_name("Dr. Appt"),
            "buffer_time_minutes": 10,
            "is_active": True,
        },
        headers=owner_headers,
    )
    assert prof_resp.status_code == 201
    prof_id = int(
        prof_resp.json()["message"].split("PfID = ")[1].split(",")[0].rstrip(".")
    )

    proc_resp = await client.post(
        "/v1/procedures",
        json={
            "organization_id": org_id,
            "name": unique_name("Appt Procedure"),
            "duration_minutes": 30,
            "price": "100.00",
            "is_active": True,
        },
        headers=owner_headers,
    )
    assert proc_resp.status_code == 201
    proc_id = int(
        proc_resp.json()["message"].split("ProcedureID = ")[1].split(",")[0].rstrip(".")
    )

    with patch(
        "app.api.v1.routes.professionals.search_professional_by_id",
        new=search_professional_as_dict,
    ):
        link_resp = await client.post(
            f"/v1/professionals/{prof_id}/procedures",
            json={
                "organization_id": org_id,
                "procedure_id": proc_id,
                "is_active": True,
            },
            headers=owner_headers,
        )
        assert link_resp.status_code == 201

    with patch(
        "app.api.v1.routes.professionals.search_professional_by_id",
        new=search_professional_as_dict,
    ):
        for day in range(1, 8):
            await client.post(
                f"/v1/professionals/{prof_id}/working-hours",
                json={
                    "weekday": day,
                    "start_time": "08:00:00",
                    "end_time": "18:00:00",
                    "is_active": True,
                },
                headers=owner_headers,
            )

    cust_resp = await client.post(
        "/v1/customers",
        json={
            "organization_id": org_id,
            "name": unique_name("Customer Appt"),
            "email": unique_email(),
            "phone": "+5511988888888",
            "is_active": True,
        },
        headers=owner_headers,
    )
    assert cust_resp.status_code == 201
    cust_id = int(
        cust_resp.json()["message"].split("CustomerID = ")[1].split(",")[0].rstrip(".")
    )

    return {
        "org_id": org_id,
        "owner_headers": owner_headers,
        "prof_id": prof_id,
        "proc_id": proc_id,
        "cust_id": cust_id,
    }
