"""Server-rendered entry points for the Neuroslop cabinet."""

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates


router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def render(
    request: Request,
    template: str,
    title: str,
    page: str,
    script: str,
    *,
    active: str = "",
    record_id: str = "",
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name=template,
        context={
            "title": title,
            "page": page,
            "script": script,
            "active": active,
            "record_id": record_id,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/")
def home() -> RedirectResponse:
    return RedirectResponse("/operations", status_code=303)


@router.get("/login", response_class=HTMLResponse)
def login(request: Request) -> HTMLResponse:
    return render(request, "auth.html", "Вход", "login", "auth.js")


@router.get("/register", response_class=HTMLResponse)
def register(request: Request) -> HTMLResponse:
    return render(request, "auth.html", "Регистрация", "register", "auth.js")


@router.get("/operations", response_class=HTMLResponse)
def operations(request: Request) -> HTMLResponse:
    return render(request, "operations.html", "История операций", "operations", "operations.js", active="operations")


@router.get("/topups/new", response_class=HTMLResponse)
def new_topup(request: Request) -> HTMLResponse:
    return render(request, "topup-new.html", "Пополнение", "topup-new", "payments.js", active="operations")


@router.get("/topups/{topup_id}", response_class=HTMLResponse)
def topup(request: Request, topup_id: str) -> HTMLResponse:
    return render(request, "topup.html", "Пополнение", "topup", "payments.js", active="operations", record_id=topup_id)


@router.get("/models", response_class=HTMLResponse)
def models(request: Request) -> HTMLResponse:
    return render(request, "models.html", "Текстовые модели", "models", "models.js", active="models")


@router.get("/chat", response_class=HTMLResponse)
def chat(request: Request) -> HTMLResponse:
    return render(request, "chat.html", "Чат", "chat", "orders.js", active="chat")


@router.get("/orders/{order_id}", response_class=HTMLResponse)
def order(request: Request, order_id: str) -> HTMLResponse:
    return render(request, "order.html", "Заказ", "order", "orders.js", active="operations", record_id=order_id)


@router.get("/keys", response_class=HTMLResponse)
def keys(request: Request) -> HTMLResponse:
    return render(request, "keys.html", "API-ключи", "keys", "keys.js", active="keys")
