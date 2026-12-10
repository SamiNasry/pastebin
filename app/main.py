from fastapi import FastAPI
from app import models
from app.routes import api, pages


app = FastAPI(title="pastebin")


# Registered before the routers: FastAPI matches routes in registration order, and the
# pages router's catch-all `/{paste_id}` would otherwise swallow `/health` as a paste id.
@app.get("/health")
def health():
    return {"status": "ok"}


app.include_router(api.router)
app.include_router(pages.router)
