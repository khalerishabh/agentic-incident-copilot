from fastapi import APIRouter, HTTPException

SERVICE = "inventory"
router = APIRouter()
FULL_STOCK = 10_000
STOCK = {f"SKU-{i}": {"qty": FULL_STOCK, "price": 10.0 * i} for i in range(1, 6)}


@router.post("/reserve")
async def reserve(body: dict):
    item = STOCK.get(body.get("sku"))
    if item is None:
        raise HTTPException(404, "unknown sku")
    qty = int(body.get("qty", 1))
    if item["qty"] < qty:
        # Restock instead of failing: the load generator runs for hours, and once stock ran
        # out every order stopped before reaching payments, silently ending its traffic.
        item["qty"] = FULL_STOCK
    item["qty"] -= qty
    return {"sku": body["sku"], "reserved": qty, "price": item["price"]}


@router.get("/stock/{sku}")
async def stock(sku: str):
    if sku not in STOCK:
        raise HTTPException(404, "unknown sku")
    return STOCK[sku]
