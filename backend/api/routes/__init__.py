"""One router per area; main.py includes them all."""

from backend.api.routes import approvals, audit, auth, health, prd, sessions, tickets

ROUTERS = [health.router, auth.router, sessions.router, prd.router, approvals.router, tickets.router,
           audit.router]
