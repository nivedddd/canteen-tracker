from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import List
import sqlite3
import json 

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], 
    allow_credentials=False,
    allow_methods=["*"], 
    allow_headers=["*"],
)

# --- DATABASE SETUP ---
conn = sqlite3.connect("canteen.db", check_same_thread=False)
cursor = conn.cursor()

cursor.execute('''CREATE TABLE IF NOT EXISTS order_history (id INTEGER PRIMARY KEY AUTOINCREMENT, token_number INTEGER, items TEXT, status TEXT)''')
cursor.execute('''CREATE TABLE IF NOT EXISTS menu_items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price INTEGER)''')
cursor.execute("SELECT COUNT(*) FROM menu_items")
if cursor.fetchone()[0] == 0:
    cursor.execute("INSERT INTO menu_items (name, price) VALUES ('Samosa', 15), ('Tea', 10), ('Meals', 50)")
conn.commit()
# ----------------------

# --- WEBSOCKET CONNECTION MANAGER ---
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        self.active_connections.remove(websocket)

    async def broadcast(self, message: str):
        for connection in self.active_connections:
            await connection.send_text(message)

manager = ConnectionManager()
# ------------------------------------

current_token = 0
active_orders = []
ready_tokens = []

# --- DATA MODELS ---
class FoodItem(BaseModel):
    name: str
    qty: int
    price: int = 0  # CRITICAL: This tells Python to accept the price from the Biller

class OrderRequest(BaseModel):
    items: List[FoodItem]

class NewMenuItem(BaseModel):
    name: str
    price: int

# --- ENDPOINTS ---
@app.get("/menu")
def get_menu():
    cursor.execute("SELECT name, price FROM menu_items")
    return [{"name": row[0], "price": row[1]} for row in cursor.fetchall()]

@app.post("/add-menu-item")
def add_menu_item(item: NewMenuItem):
    cursor.execute("INSERT INTO menu_items (name, price) VALUES (?, ?)", (item.name, item.price))
    conn.commit()
    return {"message": f"Successfully added {item.name}!"}

@app.post("/create-order")
def create_order(order: OrderRequest):
    global current_token, active_orders, ready_tokens
    
    current_token += 1
    if current_token > 100: current_token = 1
        
    # CRITICAL: We are saving name, qty, AND price here so the receipt can do the math
    formatted_items = [{"name": item.name, "qty": item.qty, "price": item.price} for item in order.items]
    
    new_order = {
        "token_number": current_token,
        "items": formatted_items,
        "status": "preparing"
    }
    active_orders.append(new_order)
    if current_token in ready_tokens: ready_tokens.remove(current_token)

    items_string = json.dumps(formatted_items) 
    cursor.execute("INSERT INTO order_history (token_number, items, status) VALUES (?, ?, ?)", 
                   (current_token, items_string, "preparing"))
    conn.commit()
    
    return {"message": "Success!", "token_number": current_token}

@app.get("/kitchen-display")
def get_kitchen_orders():
    return {"orders": active_orders}

@app.post("/mark-ready/{token_number}")
async def mark_ready(token_number: int):
    global active_orders, ready_tokens
    
    active_orders = [order for order in active_orders if order["token_number"] != token_number]
    if token_number not in ready_tokens: ready_tokens.append(token_number)
    
    cursor.execute("UPDATE order_history SET status = 'ready' WHERE token_number = ?", (token_number,))
    conn.commit()
    
    # Broadcast to phones instantly
    await manager.broadcast(json.dumps({"token_number": token_number, "status": "ready"}))
    return {"message": f"Token {token_number} is ready!"}

@app.get("/order-status/{token_number}")
def get_status(token_number: int):
    # 1. Check active memory (kitchen is currently cooking it)
    for order in active_orders:
        if order["token_number"] == token_number: 
            return {"status": "preparing", "items": order["items"]}
            
    # 2. Check permanent database (it is already ready, or it's an old order)
    cursor.execute("SELECT items, status FROM order_history WHERE token_number = ?", (token_number,))
    row = cursor.fetchone()
    if row:
        return {"status": row[1], "items": json.loads(row[0])}
        
    return {"status": "not found", "items": []}

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)

# THIS MUST BE THE ABSOLUTE LAST LINE
from fastapi.responses import FileResponse

@app.get("/student")
async def get_student_page():
    # This forces the server to send the file when you go to /student
    return FileResponse("student.html")

@app.get("/")
async def get_index():
    return FileResponse("student.html")
app.mount("/", StaticFiles(directory=".", html=True), name="static")