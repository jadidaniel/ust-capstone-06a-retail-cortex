"""
Generates data/retail_orders.db — 15 synthetic customer orders (ORD-1001..ORD-1015)
for 5 distinct synthetic customers, per the capstone's dummy-data prompt.

Pure stdlib (sqlite3) by design: this script must run with zero third-party
dependencies so it works identically in any environment, including this sandbox.

Run: python3 data/seed_orders_db.py
"""
import sqlite3
import os
import random

DB_PATH = os.path.join(os.path.dirname(__file__), "retail_orders.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    item TEXT NOT NULL,
    sku TEXT NOT NULL,
    price REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('Shipped', 'Delayed', 'Delivered', 'Processing')),
    warehouse TEXT NOT NULL,
    warehouse_stock INTEGER NOT NULL,
    order_date TEXT NOT NULL,
    customer_email TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS warehouse_inventory (
    sku TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    stock INTEGER NOT NULL,
    PRIMARY KEY (sku, warehouse)
);

CREATE TABLE IF NOT EXISTS refund_requests (
    request_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    requested_amount REAL NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | auto_approved | hitl_pending | hitl_approved | hitl_denied
    requires_hitl INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by TEXT,
    supervisor_hitl_approved INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);
"""

# 5 synthetic customers, 15 orders total (3 each), deliberately including:
#  - a Delayed order (WISMO scenario)
#  - a Delivered order within the 30-day return window (return scenario)
#  - an item with low/zero stock at its home warehouse (inventory-substitution scenario)
CUSTOMERS = [
    ("cust-001", "jordan.ellis@example-mail.test"),
    ("cust-002", "priya.menon@example-mail.test"),
    ("cust-003", "marcus.webb@example-mail.test"),
    ("cust-004", "aiko.tanaka@example-mail.test"),
    ("cust-005", "sofia.reyes@example-mail.test"),
]

ITEMS = [
    ("Wireless Noise-Cancelling Headphones", "SKU-AUDIO-204", 89.99),
    ("Stainless Steel Water Bottle 1L", "SKU-HOME-118", 24.50),
    ("Men's Running Shoes - Size 10", "SKU-SHOE-742", 64.00),
    ("4K Streaming Media Stick", "SKU-ELEC-330", 39.99),
    ("Organic Cotton Bath Towel Set", "SKU-HOME-556", 32.00),
    ("Bluetooth Mechanical Keyboard", "SKU-ELEC-410", 74.25),
    ("Women's Yoga Leggings - Medium", "SKU-APP-215", 28.00),
    ("Stainless Steel Chef Knife Set", "SKU-HOME-891", 112.00),
    ("Portable Power Bank 20000mAh", "SKU-ELEC-507", 34.99),
    ("Ceramic Non-Stick Frying Pan 10in", "SKU-HOME-663", 42.75),
]

WAREHOUSES = ["WH-EAST-NJ", "WH-CENTRAL-TX", "WH-WEST-CA"]

STATUSES = ["Shipped", "Delayed", "Delivered", "Processing"]


def build():
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)

    rng = random.Random(42)  # deterministic synthetic data
    order_rows = []
    order_num = 1001
    for cust_id, email in CUSTOMERS:
        for _ in range(3):
            item, sku, price = rng.choice(ITEMS)
            status = rng.choice(STATUSES)
            warehouse = rng.choice(WAREHOUSES)
            stock = rng.choice([0, 0, 2, 5, 18, 40])  # bias toward low/zero stock
            order_id = f"ORD-{order_num}"
            order_date = f"2026-11-{rng.randint(1, 28):02d}"
            order_rows.append(
                (order_id, cust_id, item, sku, price, status, warehouse, stock, order_date, email)
            )
            order_num += 1

    conn.executemany(
        """INSERT INTO orders
           (order_id, user_id, item, sku, price, status, warehouse, warehouse_stock, order_date, customer_email)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        order_rows,
    )

    # Cross-warehouse inventory table so InventoryAgent can find substitutes
    inv_rows = []
    for _, sku, _ in ITEMS:
        for wh in WAREHOUSES:
            inv_rows.append((sku, wh, rng.choice([0, 3, 7, 15, 30, 60])))
    conn.executemany(
        "INSERT OR REPLACE INTO warehouse_inventory (sku, warehouse, stock) VALUES (?, ?, ?)",
        inv_rows,
    )

    conn.commit()
    conn.close()
    print(f"Seeded {len(order_rows)} orders and {len(inv_rows)} inventory rows -> {DB_PATH}")


if __name__ == "__main__":
    build()
