from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import os
from decimal import Decimal

from src.routers import auth, users, products, customers, vendors, salesman, salesman_attendance, stock, expenses, customer_invoice, refunds, admin, pos, walkin_invoice, walkin_refund, category, brand, expense_type, sales_view, duplicate_bill, customer_category, ideal_price, rush_pricing, dtf_pricing, quotation, price_modifier, warehouse_stock, warehouse_customers, warehouse_vendors, warehouse_invoice, warehouse_sales_view, shop_order, demand, demand_category, demand_item, tournament, cash_deposit, payment_proof, ready_articles, warehouse_batches, shop_batches, qz
from src.utils.error_handlers import setup_error_handlers
from src.middleware.security import SecurityHeadersMiddleware
from src.utils.metrics import MetricsMiddleware, start_metrics_server
from src.utils.structured_logging import setup_structured_logging, CorrelationIdMiddleware
from src.middleware.compression import CompressionMiddleware
from src.utils.tracing import setup_tracing

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    from src.app_startup import initialize_database
    from src.database.database import init_cache
    await initialize_database()
    
    # Initialize Redis cache
    await init_cache()

    # Start metrics server in a background thread
    import threading
    from src.utils.metrics import start_metrics_server
    metrics_thread = threading.Thread(target=start_metrics_server, daemon=True)
    metrics_thread.start()

    # Tournament schedule sync (cricket + football) - just twice a day
    # (09:00 and 21:00, local time / TZ=Asia/Karachi), well under either
    # free-tier daily quota. Admin's "Sync Now" button on /tournaments
    # triggers both sources on demand for anything in between.
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from src.services.sports_sync import run_cricket_sync_job, run_football_sync_job
    scheduler = AsyncIOScheduler()
    scheduler.add_job(run_cricket_sync_job, "cron", hour="9,21", minute=0, next_run_time=None)
    scheduler.add_job(run_football_sync_job, "cron", hour="9,21", minute=5, next_run_time=None)
    scheduler.start()

    # Catch-up: this scheduler holds jobs in memory only, so a 9am/21pm cron
    # tick is silently missed whenever the process isn't up at that exact
    # moment (e.g. container restarted / machine was off). On every startup,
    # run any source whose last recorded sync is stale (or missing) once,
    # so a missed cycle doesn't mean waiting until the next 9/21 slot.
    import asyncio
    import logging
    from datetime import datetime, timedelta
    from sqlalchemy import select as _select
    from src.database.database import session_factories
    from src.models.sync_status import SyncStatus
    from src.models.tournament import TournamentSource

    logger = logging.getLogger(__name__)

    async def _catch_up_stale_syncs():
        # A source is stale if it is stale in ANY branch DB (e.g. a newly added
        # branch has never been synced); the job then refreshes every branch.
        stale_cutoff = datetime.now() - timedelta(hours=13)
        stale_sources = set()
        for branch_code, factory in session_factories.items():
            try:
                async with factory() as db:
                    result = await db.execute(_select(SyncStatus))
                    rows = {row.source: row for row in result.scalars().all()}
            except Exception as exc:
                logger.error(f"Tournament catch-up check failed [{branch_code}]: {exc}")
                continue
            for source in (TournamentSource.CRICAPI, TournamentSource.API_FOOTBALL):
                row = rows.get(source)
                if row is None or row.last_run_at < stale_cutoff:
                    stale_sources.add(source)

        if TournamentSource.CRICAPI in stale_sources:
            asyncio.create_task(run_cricket_sync_job())
        if TournamentSource.API_FOOTBALL in stale_sources:
            asyncio.create_task(run_football_sync_job())

    asyncio.create_task(_catch_up_stale_syncs())

    yield

    # Shutdown
    scheduler.shutdown(wait=False)
    from src.database.database import close_cache
    await close_cache()

app = FastAPI(
    title="Regal POS Backend",
    description="Backend API for Regal POS system with exact parity to admin dashboard",
    version="1.0.0",
    lifespan=lifespan,
    # Configure JSON encoders to handle Decimal serialization
    json_encoders={Decimal: float}
)

# Setup structured logging
setup_structured_logging(level="INFO", format_type="json")

# Setup error handlers
setup_error_handlers(app)

# Add correlation ID middleware
app.add_middleware(CorrelationIdMiddleware)

# Add compression middleware
app.add_middleware(CompressionMiddleware)

# Setup and add tracing middleware
app = setup_tracing(app)

# Metrics middleware
app.add_middleware(MetricsMiddleware)

# Security headers middleware
app.add_middleware(SecurityHeadersMiddleware)

# CORS middleware - More secure configuration for production
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("ALLOWED_ORIGINS", "").split(",") if os.getenv("ALLOWED_ORIGINS") else ["http://localhost:3000", "http://127.0.0.1:3000"],  # Specify your frontend URLs
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    # Expose headers that browsers are allowed to access
    expose_headers=["Access-Control-Allow-Origin", "Access-Control-Allow-Credentials"]
)

@app.get("/")
def read_root():
    return {"message": "Welcome to Regal POS Backend API"}

@app.get("/health")
def health_check():
    return {"status": "healthy", "service": "regal-pos-backend"}

@app.get("/health/db")
async def db_health():
    """Check database connectivity of every branch database"""
    from sqlmodel import select
    from fastapi.responses import JSONResponse
    from src.models.user import User
    from src.models.customer_invoice import CustomerInvoice
    from src.database.database import session_factories

    branches = {}
    for branch_code, factory in session_factories.items():
        try:
            async with factory() as session:
                # Check that we can query both user and customer invoice tables
                await session.execute(select(User).limit(1))
                await session.execute(select(CustomerInvoice).limit(1))
            branches[branch_code] = {"status": "healthy"}
        except Exception as e:
            branches[branch_code] = {"status": "unhealthy", "error": str(e)}

    healthy = all(b["status"] == "healthy" for b in branches.values())
    body = {"status": "healthy" if healthy else "unhealthy", "service": "database", "branches": branches}
    return body if healthy else JSONResponse(status_code=503, content=body)

@app.get("/health/ready")
def readiness_check():
    """Check if the service is ready to serve traffic"""
    # Add any additional readiness checks here
    # For example, checking if all required services are available
    return {"status": "ready", "service": "regal-pos-backend"}

@app.get("/health/customer-invoice")
async def customer_invoice_health():
    """Check customer invoice functionality"""
    from sqlmodel import select
    from src.models.customer_invoice import CustomerInvoice

    try:
        from src.database.database import AsyncSessionLocal
        async with AsyncSessionLocal() as session:
            # Try to query the customer invoice table
            stmt = select(CustomerInvoice).limit(1)
            result = await session.execute(stmt)
            # Just test that we can execute the query
            _ = result.scalars().first()
        return {"status": "healthy", "service": "customer-invoice"}
    except Exception as e:
        return {"status": "unhealthy", "service": "customer-invoice", "error": str(e)}, 503

# Include routers
app.include_router(auth.router, prefix="/auth", tags=["authentication"])
app.include_router(users.router, prefix="/users", tags=["users"])
app.include_router(products.router, prefix="/products", tags=["products"])
app.include_router(category.router, tags=["category"])
app.include_router(brand.router, tags=["brand"])
app.include_router(customers.router, prefix="/customers", tags=["customers"])
app.include_router(vendors.router, prefix="/vendors", tags=["vendors"])
app.include_router(salesman.router, prefix="/salesman", tags=["salesman"])
app.include_router(salesman_attendance.router, prefix="/salesman-attendance", tags=["salesman-attendance"])
app.include_router(stock.router, prefix="/stock", tags=["stock"])
app.include_router(expenses.router, tags=["expenses"])
app.include_router(customer_invoice.router, prefix="/customerinvoice", tags=["customer-invoice"])
app.include_router(refunds.router, prefix="/refunds", tags=["refunds"])
app.include_router(pos.router, prefix="/pos", tags=["pos"])
app.include_router(admin.router, prefix="/admin", tags=["admin"])
app.include_router(walkin_invoice.router, prefix="/walkininvoice", tags=["walkininvoice"])
app.include_router(walkin_refund.router, prefix="/walkinrefund", tags=["walkinrefund"])
app.include_router(expense_type.router, tags=["expensetype"])
app.include_router(sales_view.router, prefix="/salesview", tags=["salesview"])
app.include_router(duplicate_bill.router, prefix="/duplicatebill", tags=["duplicate-bill"])
app.include_router(customer_category.router, tags=["customer-category"])
app.include_router(ideal_price.router, tags=["ideal-pricing"])
app.include_router(rush_pricing.router, tags=["rush-pricing"])
app.include_router(dtf_pricing.router, tags=["dtf-pricing"])
app.include_router(ready_articles.router, tags=["ready-articles"])
app.include_router(quotation.router, tags=["quotation"])
app.include_router(price_modifier.router, tags=["price-modifiers"])
app.include_router(warehouse_stock.router, tags=["warehouse-stock"])
app.include_router(warehouse_customers.router, prefix="/warehouse-customers", tags=["warehouse-customers"])
app.include_router(warehouse_vendors.router, prefix="/warehouse-vendors", tags=["warehouse-vendors"])
app.include_router(warehouse_invoice.router, tags=["warehouse-invoice"])
app.include_router(warehouse_sales_view.router, tags=["warehouse-salesview"])
app.include_router(shop_order.router, prefix="/shoporder", tags=["shop-order"])
app.include_router(demand.router, prefix="/demand", tags=["demand"])
app.include_router(demand_category.router, tags=["demand-category"])
app.include_router(demand_item.router, tags=["demand-item"])
app.include_router(tournament.router, prefix="/tournament", tags=["tournament"])
app.include_router(cash_deposit.router, tags=["cash-deposits"])
app.include_router(payment_proof.router, tags=["payment-proofs"])
app.include_router(payment_proof.record_router, tags=["payments-record"])
app.include_router(warehouse_batches.router, tags=["warehouse-batches"])
app.include_router(shop_batches.router, tags=["shop-batches"])
app.include_router(qz.router, tags=["qz-tray"])

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)