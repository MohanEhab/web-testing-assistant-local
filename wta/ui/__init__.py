"""The web pages. wta/app.py imports wta/ui/routes.py and includes its `router` at /.

wta/ui/page_route.py holds `PageRoute` and the helpers every page module shares. wta/ui/routes.py and
the Phase 2 page modules (routes_plan.py, routes_runs.py, routes_maintenance.py) build on it, and
wta/ui/routes.py includes the Phase 2 routers at its end. No page module imports wta/ui/routes.py, so
the package needs no import of its own to fix the order: any module can be imported first.
"""
