from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator
from typing import List
import sqlite3
import json
import os

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- DATABASE SETUP ---
DB_PATH = os.environ.get("DB_PATH", "canteen.db")

def get_db():
    """Get a fresh DB connection per request (thread-safe)."""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    """Initialize tables and seed data if needed."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''CREATE TABLE IF NOT EXISTS order_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token_number INTEGER,
        items TEXT,
        status TEXT DEFAULT 'preparing'
    )''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS menu_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        price INTEGER NOT NULL
    )''')
    cursor.execute("SELECT COUNT(*) FROM menu_items")
    if cursor.fetchone()[0] == 0:
        cursor.executemany(
            "INSERT INTO menu_items (name, price) VALUES (?, ?)",
            [('Samosa', 15), ('Tea', 10), ('Meals', 50)]
        )
    conn.commit()
    conn.close()

init_db()

# --- WEBSOCKET MANAGER ---
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: str):
        disconnected = []
        for connection in self.active_connections:
            try:
                await connection.send_text(message)
            except Exception:
                disconnected.append(connection)
        for conn in disconnected:
            self.disconnect(conn)

manager = ConnectionManager()

# --- DATA MODELS ---
class FoodItem(BaseModel):
    name: str
    qty: int

    @field_validator('name')
    @classmethod
    def name_must_be_valid(cls, v):
        v = v.strip()
        if not v or len(v) > 100:
            raise ValueError('Item name must be between 1 and 100 characters')
        return v

    @field_validator('qty')
    @classmethod
    def qty_must_be_positive(cls, v):
        if v <= 0:
            raise ValueError('Quantity must be greater than 0')
        return v

class OrderRequest(BaseModel):
    items: List[FoodItem]

    @field_validator('items')
    @classmethod
    def items_must_not_be_empty(cls, v):
        if not v:
            raise ValueError('Order must have at least one item')
        return v

class NewMenuItem(BaseModel):
    name: str
    price: int

    @field_validator('name')
    @classmethod
    def name_must_be_valid(cls, v):
        v = v.strip()
        if not v or len(v) > 100:
            raise ValueError('Item name must be between 1 and 100 characters')
        return v

    @field_validator('price')
    @classmethod
    def price_must_be_positive(cls, v):
        if v <= 0:
            raise ValueError('Price must be greater than 0')
        return v

# --- API ENDPOINTS ---
@app.get("/menu")
def get_menu():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT name, price FROM menu_items")
    items = [{"name": row["name"], "price": row["price"]} for row in cursor.fetchall()]
    conn.close()
    return items

@app.post("/add-menu-item")
def add_menu_item(item: NewMenuItem):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO menu_items (name, price) VALUES (?, ?)", (item.name, item.price))
    conn.commit()
    conn.close()
    return {"message": f"Successfully added {item.name}!"}

@app.post("/create-order")
def create_order(order: OrderRequest):
    conn = get_db()
    cursor = conn.cursor()

    # Look up prices server-side — don't trust the client
    cursor.execute("SELECT name, price FROM menu_items")
    price_map = {row["name"]: row["price"] for row in cursor.fetchall()}

    formatted_items = []
    for item in order.items:
        if item.name not in price_map:
            conn.close()
            raise HTTPException(status_code=400, detail=f"Item '{item.name}' is not on the menu")
        formatted_items.append({
            "name": item.name,
            "qty": item.qty,
            "price": price_map[item.name]
        })

    # Get next token number (wraps at 100)
    cursor.execute("SELECT MAX(token_number) FROM order_history")
    row = cursor.fetchone()
    current_token = (row[0] or 0) + 1
    if current_token > 100:
        current_token = 1

    items_string = json.dumps(formatted_items)
    cursor.execute(
        "INSERT INTO order_history (token_number, items, status) VALUES (?, ?, ?)",
        (current_token, items_string, "preparing")
    )
    conn.commit()
    conn.close()

    return {"message": "Success!", "token_number": current_token}

@app.get("/kitchen-display")
def get_kitchen_orders():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT token_number, items FROM order_history WHERE status = 'preparing'")
    orders = []
    for row in cursor.fetchall():
        orders.append({
            "token_number": row["token_number"],
            "items": json.loads(row["items"]),
            "status": "preparing"
        })
    conn.close()
    return {"orders": orders}

@app.post("/mark-ready/{token_number}")
async def mark_ready(token_number: int):
    conn = get_db()
    cursor = conn.cursor()

    # Check the order exists and is currently preparing
    cursor.execute("SELECT id FROM order_history WHERE token_number = ? AND status = 'preparing'", (token_number,))
    if not cursor.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail=f"No preparing order found for token {token_number}")

    cursor.execute("UPDATE order_history SET status = 'ready' WHERE token_number = ? AND status = 'preparing'", (token_number,))
    conn.commit()
    conn.close()

    # Broadcast to phones instantly
    await manager.broadcast(json.dumps({"token_number": token_number, "status": "ready"}))
    return {"message": f"Token {token_number} is ready!"}

@app.get("/order-status/{token_number}")
def get_status(token_number: int):
    conn = get_db()
    cursor = conn.cursor()

    # Get the most recent order for this token number
    cursor.execute(
        "SELECT items, status FROM order_history WHERE token_number = ? ORDER BY id DESC LIMIT 1",
        (token_number,)
    )
    row = cursor.fetchone()
    conn.close()

    if not row:
        raise HTTPException(status_code=404, detail="Order not found")

    return {"status": row["status"], "items": json.loads(row["items"])}

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)

# --- SERVE HTML FILES (MUST BE LAST) ---
app.mount("/", StaticFiles(directory=".", html=True), name="static")