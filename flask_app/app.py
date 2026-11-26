import os
import hmac
import html
import json
import time
import sqlite3
from collections import defaultdict
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session
from dotenv import load_dotenv
import bricklink_api as bl

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-change-me")

# Bakom nginx: lita på X-Forwarded-For/-Proto så att Flask vet att det är HTTPS
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Sätt SECURE_COOKIES=1 när appen körs bakom HTTPS
if os.environ.get("SECURE_COOKIES") == "1":
    app.config.update(
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )

APP_PASSWORD = os.environ.get("APP_PASSWORD", "")

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "picks.db")


def get_db():
    db = sqlite3.connect(DB_PATH)
    db.execute("""CREATE TABLE IF NOT EXISTS picks (
        order_id INTEGER NOT NULL,
        pick_id TEXT NOT NULL,
        PRIMARY KEY (order_id, pick_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS hidden_colors (
        color_id INTEGER PRIMARY KEY
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS wanted_items (
        position INTEGER NOT NULL,
        data TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS api_cache (
        cache_key TEXT PRIMARY KEY,
        data TEXT NOT NULL,
        fetched_at REAL NOT NULL
    )""")
    return db


CATALOG_CACHE_SECONDS = 30 * 24 * 3600


def cached_catalog(key, fetch, max_age=None):
    """Katalogdata ändras sällan; cacha i SQLite för att spara på BrickLinks API-kvot."""
    if max_age is None:
        max_age = CATALOG_CACHE_SECONDS
    db = get_db()
    try:
        row = db.execute("SELECT data, fetched_at FROM api_cache WHERE cache_key = ?",
                         (key,)).fetchone()
        if row and time.time() - row[1] < max_age:
            return json.loads(row[0])
        data = fetch()
        db.execute("INSERT OR REPLACE INTO api_cache (cache_key, data, fetched_at) VALUES (?, ?, ?)",
                   (key, json.dumps(data), time.time()))
        db.commit()
        return data
    finally:
        db.close()


MAX_FIGS_PER_PART = 25
PRICE_CACHE_SECONDS = 7 * 24 * 3600


@app.route("/api/catalog_price/<item_type>/<path:item_no>")
def api_catalog_price(item_type, item_no):
    """Genomsnittligt försäljningspris (begagnad) för en artikel i en färg, cachat en vecka."""
    color_id = request.args.get("color_id", type=int) or None
    try:
        data = cached_catalog(
            f"price:{item_type}:{item_no}:{color_id or 0}:U",
            lambda: bl.get_price_guide(item_type, item_no, color_id, "U"),
            max_age=PRICE_CACHE_SECONDS,
        )
        avg = data.get("avg_price")
        avg = float(avg) if avg not in (None, "") else 0.0
        return jsonify({
            "avg_price": avg or None,
            "currency": data.get("currency_code", ""),
            "sold": data.get("total_quantity") or 0,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/minifigs")
def minifigs():
    return render_template("minifigs.html", max_figs=MAX_FIGS_PER_PART)


@app.route("/api/minifigs/seeds")
def api_minifig_seeds():
    """Lagersaldo per del och färg, plus de torsos analysen utgår från."""
    try:
        inventory = bl.get_inventory()
        bl.enrich_with_category_names(inventory)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    stock = defaultdict(int)
    stockroom = defaultdict(int)  # del av stock som ligger i Stockroom
    lots = defaultdict(list)      # enskilda lagerposter per del, för att kunna plocka från dem
    seeds = {}
    for entry in inventory:
        item = entry.get("item", {})
        itype, no, color_id = item.get("type"), item.get("no"), entry.get("color_id", 0)
        key = f"{itype}|{no}|{color_id}"
        stock[key] += entry.get("quantity", 0)
        if entry.get("is_stock_room"):
            stockroom[key] += entry.get("quantity", 0)
        lots[key].append({
            "inventory_id": entry.get("inventory_id"),
            "quantity": entry.get("quantity", 0),
            "stock_room": bool(entry.get("is_stock_room")),
            "condition": entry.get("new_or_used", ""),
            "remarks": entry.get("remarks") or "",
        })
        if itype == "PART" and "torso" in entry.get("category_name", "").lower():
            seeds[(no, color_id)] = {
                "no": no,
                "color_id": color_id,
                "color_name": entry.get("color_name", ""),
                "name": item.get("name", ""),
            }
    return jsonify({"seeds": list(seeds.values()), "stock": stock, "stockroom": stockroom, "lots": lots})


@app.route("/api/minifigs/build", methods=["POST"])
def api_minifig_build():
    """Lägg en byggd minifigur i butiken och dra av delarna från de valda lagerposterna.

    Alla lagerposter kontrolleras innan något ändras. Därefter skapas figuren,
    och först sedan dras delarna av, så att inget plockas bort om figuren inte gick att skapa.
    """
    data = request.get_json(silent=True) or {}
    fig_no = str(data.get("fig_no", "")).strip()
    if not fig_no:
        return jsonify({"error": "Figurnummer saknas"}), 400
    try:
        price = float(str(data.get("unit_price", "")).replace(",", "."))
    except ValueError:
        return jsonify({"error": "Ogiltigt pris"}), 400
    if price <= 0:
        return jsonify({"error": "Priset måste vara större än 0"}), 400
    condition = data.get("condition", "U") if data.get("condition") in ("N", "U") else "U"

    need = defaultdict(int)
    try:
        for t in data.get("take") or []:
            qty = int(t["quantity"])
            if qty <= 0:
                raise ValueError
            need[int(t["inventory_id"])] += qty
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Ogiltig lista över delar att plocka"}), 400

    # 1. Kontrollera aktuella saldon innan något ändras
    current = {}
    short = []
    try:
        for inv_id, qty in need.items():
            lot = bl.get_inventory_item(inv_id)
            current[inv_id] = int(lot.get("quantity", 0))
            if current[inv_id] < qty:
                item = lot.get("item", {})
                short.append(f"{item.get('no', inv_id)}: behöver {qty}, posten har {current[inv_id]}")
    except Exception as e:
        return jsonify({"error": f"Kunde inte kontrollera lagret: {e}"}), 502
    if short:
        return jsonify({"error": "Lagret har ändrats och räcker inte: " + "; ".join(short)}), 409

    # 2. Lägg figuren i butiken
    try:
        created = bl.create_inventory_item(
            item_no=fig_no, item_type="MINIFIG", color_id=0, quantity=1, unit_price=price,
            condition=condition, remarks=data.get("remarks", ""), stock_room=False,
        )
    except Exception as e:
        return jsonify({"error": f"Figuren kunde inte läggas in, inga delar har plockats: {e}"}), 502

    # 3. Dra av delarna
    results = []
    for inv_id, qty in need.items():
        remaining = current[inv_id] - qty
        try:
            if remaining <= 0:
                bl.delete_inventory_item(inv_id)
            else:
                bl.update_inventory_item(inv_id, quantity=remaining)
            results.append({"inventory_id": inv_id, "ok": True, "remaining": max(remaining, 0)})
        except Exception as e:
            app.logger.error("Kunde inte dra av lagerpost %s vid bygge av %s: %s", inv_id, fig_no, e)
            results.append({"inventory_id": inv_id, "ok": False, "error": str(e)})
    return jsonify({"inventory_id": created.get("inventory_id"), "results": results})


@app.route("/api/minifigs/for_part/<path:part_no>")
def api_minifigs_for_part(part_no):
    """Minifigurer som innehåller delen, med sina dellistor."""
    color_id = request.args.get("color_id", type=int)
    try:
        supersets = cached_catalog(
            f"supersets:PART:{part_no}:{color_id}",
            lambda: bl.get_supersets("PART", part_no, color_id),
        )
        figs = {}
        for group in supersets:
            for entry in group.get("entries", []):
                item = entry.get("item", {})
                if item.get("type") == "MINIFIG" and item.get("no") not in figs:
                    figs[item["no"]] = (html.unescape(item.get("name", "")), item.get("category_id"))

        result = []
        for fig_no, (fig_name, category_id) in list(figs.items())[:MAX_FIGS_PER_PART]:
            theme, subtheme = bl.category_theme(category_id)
            result.append({"no": fig_no, "name": fig_name, "theme": theme, "subtheme": subtheme,
                           "groups": fig_part_groups(fig_no)})
        return jsonify({"figs": result, "truncated": len(figs) > MAX_FIGS_PER_PART})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def fig_part_groups(fig_no):
    """En minifigurs delar som grupper: huvuddelen först, eventuella alternativ efter."""
    subsets = cached_catalog(
        f"subsets:MINIFIG:{fig_no}",
        lambda: bl.get_subsets("MINIFIG", fig_no),
    )
    groups = []
    for group in subsets:
        options = [
            {
                "type": e.get("item", {}).get("type"),
                "no": e.get("item", {}).get("no"),
                "name": html.unescape(e.get("item", {}).get("name", "")),
                "color_id": e.get("color_id", 0),
                "quantity": e.get("quantity", 1),
                "alternate": bool(e.get("is_alternate")),
            }
            for e in group.get("entries", [])
            if not e.get("is_counterpart")
        ]
        if options:
            options.sort(key=lambda o: o["alternate"])
            groups.append(options)
    return groups


@app.route("/api/minifigs/parts/<path:fig_no>")
def api_minifig_parts(fig_no):
    """Sök en enskild minifigur: namn och dellista."""
    fig_no = fig_no.strip()
    try:
        item = cached_catalog(f"item:MINIFIG:{fig_no}", lambda: bl.get_item("MINIFIG", fig_no))
        if not item or not item.get("name"):
            return jsonify({"error": f"Hittade ingen minifigur med nummer {fig_no}"}), 404
        return jsonify({
            "no": item.get("no", fig_no),
            "name": html.unescape(item.get("name", "")),
            "groups": fig_part_groups(item.get("no", fig_no)),
        })
    except Exception as e:
        msg = str(e)
        if "404" in msg:
            return jsonify({"error": f"Hittade ingen minifigur med nummer {fig_no}"}), 404
        return jsonify({"error": msg}), 500


@app.route("/settings")
def settings():
    return render_template("settings.html")


@app.route("/api/settings/hidden_colors")
def api_get_hidden_colors():
    db = get_db()
    try:
        rows = db.execute("SELECT color_id FROM hidden_colors").fetchall()
        return jsonify([r[0] for r in rows])
    finally:
        db.close()


WANTED_TYPES = {"PART", "MINIFIG", "SET", "GEAR", "BOOK", "CATALOG", "INSTRUCTION", "ORIGINAL_BOX"}


@app.route("/api/wanted")
def api_get_wanted():
    """Önskelistan med delar som ska exporteras till en wanted-lista på BrickLink."""
    db = get_db()
    try:
        rows = db.execute("SELECT data FROM wanted_items ORDER BY position").fetchall()
        return jsonify([json.loads(r[0]) for r in rows])
    finally:
        db.close()


@app.route("/api/wanted", methods=["PUT"])
def api_set_wanted():
    data = request.get_json(silent=True)
    if not isinstance(data, list):
        return jsonify({"error": "Förväntade en lista"}), 400
    items = []
    try:
        for d in data:
            item_type = str(d["type"])
            if item_type not in WANTED_TYPES:
                raise ValueError(f"okänd typ {item_type}")
            qty = int(d["qty"])
            if qty < 1:
                raise ValueError("antal måste vara minst 1")
            items.append({
                "type": item_type,
                "no": str(d["no"]).strip(),
                "color_id": int(d.get("color_id") or 0),
                "name": str(d.get("name", ""))[:200],
                "qty": qty,
                "figs": [str(f) for f in d.get("figs", [])][:100],
            })
            if not items[-1]["no"]:
                raise ValueError("artikelnummer saknas")
    except (KeyError, TypeError, ValueError) as e:
        return jsonify({"error": f"Ogiltig rad i önskelistan: {e}"}), 400
    db = get_db()
    try:
        db.execute("DELETE FROM wanted_items")
        db.executemany("INSERT INTO wanted_items (position, data) VALUES (?, ?)",
                       [(i, json.dumps(it)) for i, it in enumerate(items)])
        db.commit()
        return jsonify({"ok": True, "count": len(items)})
    finally:
        db.close()


@app.route("/api/settings/hidden_colors", methods=["PUT"])
def api_set_hidden_colors():
    data = request.get_json()
    if not isinstance(data, list):
        return jsonify({"error": "Förväntade en lista med färg-ID"}), 400
    try:
        ids = {int(x) for x in data}
    except (TypeError, ValueError):
        return jsonify({"error": "Ogiltigt färg-ID"}), 400
    db = get_db()
    try:
        db.execute("DELETE FROM hidden_colors")
        db.executemany("INSERT INTO hidden_colors (color_id) VALUES (?)", [(i,) for i in ids])
        db.commit()
        return jsonify({"ok": True, "hidden": len(ids)})
    finally:
        db.close()


@app.route("/api/picks/<int:order_id>")
def api_get_picks(order_id):
    db = get_db()
    try:
        rows = db.execute("SELECT pick_id FROM picks WHERE order_id = ?", (order_id,)).fetchall()
        return jsonify([r[0] for r in rows])
    finally:
        db.close()


@app.route("/api/picks/<int:order_id>", methods=["POST"])
def api_set_pick(order_id):
    data = request.get_json()
    pick_id = str(data.get("pick_id", ""))
    if not pick_id:
        return jsonify({"error": "pick_id saknas"}), 400
    db = get_db()
    try:
        if data.get("picked"):
            db.execute("INSERT OR IGNORE INTO picks (order_id, pick_id) VALUES (?, ?)",
                       (order_id, pick_id))
        else:
            db.execute("DELETE FROM picks WHERE order_id = ? AND pick_id = ?",
                       (order_id, pick_id))
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()


@app.before_request
def require_login():
    if not APP_PASSWORD:
        return  # ingen inloggning konfigurerad (t.ex. lokal utveckling)
    if request.endpoint in ("login", "static"):
        return
    if not session.get("logged_in"):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Ej inloggad"}), 401
        return redirect(url_for("login", next=request.path))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        password = request.form.get("password", "")
        if APP_PASSWORD and hmac.compare_digest(password, APP_PASSWORD):
            session["logged_in"] = True
            session.permanent = True
            target = request.args.get("next", "")
            if not target.startswith("/") or target.startswith("//"):
                target = url_for("index")
            return redirect(target)
        flash("Fel lösenord.", "danger")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


TYPE_ORDER = ["PART", "SET", "MINIFIG", "BOOK", "GEAR", "CATALOG", "INSTRUCTION", "UNSORTED_LOT", "ORIGINAL_BOX"]


def _group_inventory(inventory: list) -> dict:
    """Returns {item_type: {category_name: {item_no: [entries]}}} sorted alphabetically."""
    result: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for entry in inventory:
        itype = entry.get("item", {}).get("type", "ÖVRIGT")
        cat = entry.get("category_name", "Övrigt")
        item_no = entry.get("item", {}).get("no", "")
        result[itype][cat][item_no].append(entry)

    # Sortera färgvarianter per artikel efter färgnamn
    for t in result:
        for cat in result[t]:
            for entries in result[t][cat].values():
                entries.sort(key=lambda e: e.get("color_name") or "")

    ordered = {}
    for t in TYPE_ORDER:
        if t not in result:
            continue
        ordered[t] = {}
        for cat in sorted(result[t]):
            ordered[t][cat] = dict(sorted(result[t][cat].items()))
    for t in sorted(result):
        if t not in ordered:
            ordered[t] = {}
            for cat in sorted(result[t]):
                ordered[t][cat] = dict(sorted(result[t][cat].items()))
    return ordered


def credentials_ok():
    required = ["BRICKLINK_API_KEY", "BRICKLINK_API_SECRET", "BRICKLINK_TOKEN", "BRICKLINK_TOKEN_SECRET"]
    return all(os.environ.get(k) for k in required)


@app.route("/")
def index():
    if not credentials_ok():
        flash("API-uppgifter saknas. Skapa en .env-fil baserat på .env.example.", "warning")
        return render_template("index.html", grouped={}, total=0, item_type="", error=None)
    try:
        item_type = request.args.get("item_type", "")
        inventory = bl.get_inventory(item_type or None)
        bl.enrich_with_category_names(inventory)
        grouped = _group_inventory(inventory)
        return render_template("index.html", grouped=grouped, total=len(inventory),
                               item_type=item_type, error=None)
    except Exception as e:
        return render_template("index.html", grouped={}, total=0, item_type=item_type, error=str(e))


@app.route("/item/<int:inventory_id>")
def item_detail(inventory_id):
    try:
        item = bl.get_inventory_item(inventory_id)
        return render_template("item.html", item=item)
    except Exception as e:
        flash(f"Kunde inte hämta item: {e}", "danger")
        return redirect(url_for("index"))


@app.route("/item/<int:inventory_id>/edit", methods=["GET", "POST"])
def edit_item(inventory_id):
    try:
        item = bl.get_inventory_item(inventory_id)
    except Exception as e:
        flash(f"Kunde inte hämta item: {e}", "danger")
        return redirect(url_for("index"))

    if request.method == "POST":
        try:
            quantity = int(request.form["quantity"]) if request.form.get("quantity") else None
            unit_price = request.form.get("unit_price") or None
            description = request.form.get("description")
            remarks = request.form.get("remarks")
            bl.update_inventory_item(inventory_id, quantity=quantity, unit_price=unit_price,
                                     description=description, remarks=remarks)
            flash("Inventory uppdaterat!", "success")
            return redirect(url_for("index"))
        except Exception as e:
            flash(f"Fel vid uppdatering: {e}", "danger")

    return render_template("edit_item.html", item=item)


@app.route("/item/<int:inventory_id>/delete", methods=["POST"])
def delete_item(inventory_id):
    try:
        bl.delete_inventory_item(inventory_id)
        flash("Item borttaget.", "success")
    except Exception as e:
        flash(f"Fel vid borttagning: {e}", "danger")
    return redirect(url_for("index"))


@app.route("/item/new", methods=["GET", "POST"])
def new_item():
    if request.method == "POST":
        try:
            bl.create_inventory_item(
                item_no=request.form["item_no"],
                item_type=request.form["item_type"],
                color_id=int(request.form["color_id"]),
                quantity=int(request.form["quantity"]),
                unit_price=request.form["unit_price"],
                condition=request.form.get("condition", "N"),
                description=request.form.get("description", ""),
                remarks=request.form.get("remarks", ""),
            )
            flash("Item tillagt i inventory!", "success")
            return redirect(url_for("index"))
        except Exception as e:
            flash(f"Fel vid skapande: {e}", "danger")

    return render_template("new_item.html")


@app.route("/orders")
def orders():
    try:
        status_filter = request.args.get("status", "")
        order_list = bl.get_orders(direction="in", status=status_filter or None)
        # Nyaste först
        order_list.sort(key=lambda o: o.get("date_ordered", ""), reverse=True)
        return render_template("orders.html", orders=order_list,
                               status_filter=status_filter, error=None)
    except Exception as e:
        return render_template("orders.html", orders=[], status_filter="", error=str(e))


@app.route("/orders/<int:order_id>")
def order_detail(order_id):
    try:
        order = bl.get_order(order_id)
        items = bl.get_order_items(order_id)
        bl.enrich_with_category_names(items)
        grouped_items = defaultdict(list)
        for it in items:
            grouped_items[it.get("category_name", "Övrigt")].append(it)
        grouped_items = dict(sorted(grouped_items.items()))
        return render_template("order_detail.html", order=order, grouped_items=grouped_items)
    except Exception as e:
        flash(f"Kunde inte hämta order: {e}", "danger")
        return redirect(url_for("orders"))


# JSON API-endpoints för programmatisk åtkomst
@app.route("/api/item/<item_type>/<path:item_no>")
def api_get_catalog_item(item_type, item_no):
    try:
        return jsonify(bl.get_item(item_type, item_no))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/price_guide/<item_type>/<path:item_no>")
def api_price_guide(item_type, item_no):
    try:
        color_id = request.args.get("color_id")
        condition = request.args.get("condition", "N")
        data = bl.get_price_guide(item_type, item_no, color_id, condition)
        avg_price = data.get("avg_price", "")
        return jsonify({"avg_price": avg_price})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/colors")
def api_colors():
    try:
        return jsonify(bl.get_colors())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventory", methods=["POST"])
def api_create_item():
    data = request.get_json()
    app.logger.info("POST /api/inventory: %s", data)
    try:
        result = bl.create_inventory_item(
            item_no=data["item_no"],
            item_type=data["item_type"],
            color_id=int(data["color_id"]) if data.get("color_id") else 0,
            quantity=int(data["quantity"]),
            unit_price=data["unit_price"],
            condition=data.get("condition", "N"),
            description=data.get("description", ""),
            remarks=data.get("remarks", ""),
            stock_room=bool(data.get("stock_room")),
        )
        return jsonify(result)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventory")
def api_inventory():
    try:
        item_type = request.args.get("item_type")
        return jsonify(bl.get_inventory(item_type))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventory/<int:inventory_id>", methods=["GET"])
def api_get_item(inventory_id):
    try:
        return jsonify(bl.get_inventory_item(inventory_id))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventory/<int:inventory_id>", methods=["PUT"])
def api_update_item(inventory_id):
    try:
        data = request.get_json()
        result = bl.update_inventory_item(inventory_id, **data)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/stockroom")
def stockroom():
    return render_template("stockroom.html")


@app.route("/api/inventory/<int:inventory_id>/remove", methods=["POST"])
def api_remove_from_lot(inventory_id):
    """Dra av ett antal delar från en lagerpost utifrån det aktuella saldot hos BrickLink.

    Når posten noll tas den bort helt.
    """
    data = request.get_json(silent=True) or {}
    try:
        qty = int(data.get("quantity"))
    except (TypeError, ValueError):
        return jsonify({"error": "Ogiltigt antal"}), 400
    if qty <= 0:
        return jsonify({"error": "Antalet måste vara minst 1"}), 400
    try:
        current = int(bl.get_inventory_item(inventory_id).get("quantity", 0))
        if qty > current:
            return jsonify({"error": f"Posten har bara {current} st", "remaining": current}), 409
        remaining = current - qty
        if remaining == 0:
            bl.delete_inventory_item(inventory_id)
        else:
            bl.update_inventory_item(inventory_id, quantity=remaining)
        return jsonify({"ok": True, "remaining": remaining})
    except Exception as e:
        return jsonify({"error": str(e)}), 404 if "BrickLink 404" in str(e) else 500


@app.route("/api/inventory/<int:inventory_id>", methods=["DELETE"])
def api_delete_item(inventory_id):
    try:
        bl.delete_inventory_item(inventory_id)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500



if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    app.run(debug=True, port=port)
