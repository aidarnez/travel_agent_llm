import json

from app.hybrid.venue_media import branch_photo, enrich


def entity():
    return {
        "claims": {
            k: [{"mainsnak": {"datavalue": {"value": v}}}]
            for k, v in {
                "P18": "Branch.jpg",
                "P625": {"latitude": 59.93, "longitude": 30.32, "precision": 0.0001},
            }.items()
        }
    }


def test_requires_precise_nearby_location():
    assert branch_photo(entity(), (59.93, 30.32)) == "File:Branch.jpg"
    assert not branch_photo(entity(), (59.94, 30.32))
    assert not branch_photo({}, (59, 30))


def test_chain_id_not_used_as_branch():
    rows = [
        (
            "P",
            "N1",
            "meal",
            "Cafe",
            59.93,
            30.32,
            "24/7",
            json.dumps({"wikidata": "Q42"}),
        )
    ] * 2
    enrich(rows, None)
    assert "media_credit" not in rows[0][-1]


def test_prefer_full_kitchen_over_coffee_shop():
    from app.hybrid.dining import lunch_penalty

    point = dict(role="meal", source="osm", amenity="cafe")
    assert lunch_penalty(dict(point, title="Baggins Coffee")) > lunch_penalty(
        dict(point, title="Кухня", venue={"cuisine": "russian"})
    )
