"""Multi-centre journeys. Allocate contiguous days per hub, never mix remote cities in a day."""
import json

from app.llm import complete_json


def regional_scope(brief):
    dest = str(brief.get("destination") or "").strip().casefold()
    return bool(dest and (dest == str(brief.get("country") or "").strip().casefold() or (
        dest == str(brief.get("region") or "").strip().casefold()
        and dest not in {"москва","санкт-петербург","севастополь","дубай","сингапур"})))

async def regional_hubs(brief):
    if not regional_scope(brief):
        return []
    try:
        raw = await complete_json([
        {"role":"system","content":"Назови 3–6 крупных туристических центров внутри указанного направления (страны или "
                                   "региона). Для острова — города/курорты/туристические районы. Только реально "
                                   "существующие центры внутри границ, в логичном порядке перемещения, без повторов. "
                                   "JSON {hubs: [строки с именем города и страной/регионом через запятую]}. Не включай "
                                   "само направление."},
        {"role":"user","content":json.dumps(
            {k:brief.get(k) for k in ("destination","country","region","days","interests","notes")},ensure_ascii=False)}
        ], max_tokens=300, reasoning_effort="none", label="regional_hubs")
    except Exception:
        return []
    values=raw.get("hubs")
    candidates = list(dict.fromkeys(
        x.strip() for x in values
        if isinstance(x,str) and 1<=len(x.strip())<=120 and x.strip().casefold()!=brief["destination"].casefold()
    ))[:6] if isinstance(values,list) else []
    # Verify regional membership against geocoder metadata, not the model's claim.
    from app.places import _osm
    scope = await _osm({"q":brief["destination"],"limit":3,"addressdetails":1})
    if not scope:
        return []
    target = scope[0]
    try:
        south,north,west,east = map(float,target["boundingbox"])
    except (KeyError,TypeError,ValueError):
        return []
    code=(target.get("address") or {}).get("country_code")
    verified=[]
    for hub in candidates:
        rows=await _osm({"q":hub,"limit":3,"addressdetails":1})
        for row in rows:
            try:
                lat,lon=float(row["lat"]),float(row["lon"])
            except (KeyError,TypeError,ValueError):
                continue
            if ((not code or (row.get("address") or {}).get("country_code")==code)
                    and south<=lat<=north and west<=lon<=east):
                verified.append(hub)
                break
    return verified

async def regional_plan(session, brief, favorites=()):
    from app.agent import TripPlan
    from app.osm_routes import load_osm_places
    from app.route_template_data import assemble_data
    from app.route_templates import load_template
    hubs = await regional_hubs(brief)
    days = brief["days"]
    # Allow at least two nights per hub on long trips, and avoid impossible same-day transfers.
    selected = hubs[:min(len(hubs),max(1,days//2))]
    if not selected:
        return None, hubs
    counts = [days//len(selected)+(i<days%len(selected)) for i in range(len(selected))]
    chunks=[]
    for hub, count in zip(selected,counts,strict=False):
        city=hub.split(",")[0].strip()
        plan=await load_template(session,count,favorites,city,brief.get("interests",()),brief.get("pace","moderate"))
        if plan is None:
            rows=await load_osm_places(hub,count)
            raw=assemble_data(rows,count,favorites,city,brief.get("interests",()),brief.get("pace","moderate"))
            plan=TripPlan.model_validate(raw) if raw else None
        if plan is None:
            return None,hubs
        chunks.append(plan)
    days_out=[]
    for i,plan in enumerate(chunks):
        for j,day in enumerate(plan.days):
            day.day=len(days_out)+1
            if i and j==0:
                # Reserve the first day for the intercity transfer rather than invent travel times.
                day.items=[]
                day.title="Переезд в "+selected[i].split(",")[0].strip()
                from app.agent import PlanItem
                day.items.append(PlanItem(kind="note",title=day.title,
                                          description="Время и способ переезда нужно уточнить по билетам."))
            days_out.append(day)
    return TripPlan(title=brief["destination"]+" — маршрут по дням",destination=brief["destination"],days=days_out),hubs
