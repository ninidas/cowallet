"""Budgets à ajuster (2026-11-29) : une catégorie au-dessus de son budget dans au moins 2 des 3 derniers mois."""
from app import models
from .conftest import headers
from .test_lot3 import client, _setup, _tx  # noqa: F401  (fixture partagée)

MONTHS = ((2026, 9, "Septembre 2026"), (2026, 10, "Octobre 2026"), (2026, 11, "Novembre 2026"), (2026, 12, "Décembre 2026"))


def _charge(db, month, label, amount, category="Alimentation", **kw):
    c = models.Charge(month_id=month.id, label=label, amount=amount, category=category, **kw)
    db.add(c); db.commit()
    return c


def _suggest(client, token, month):
    return client.get(f"/api/bank/months/{month.id}/budget-suggestions", headers=headers(token)).json()["rows"]


def test_repeated_overrun_is_flagged_with_average(client, db):
    token, g, (sep, oct_, nov, dec) = _setup(client, db, MONTHS)
    for m, spent in ((sep, 820.0), (oct_, 910.0), (nov, 1220.0)):
        _charge(db, m, "Courses", 600.0)
        _tx(db, m, f"t{m.month}", "EPICERIE CENTRE", amount=spent, category="Alimentation")
    courses = _charge(db, dec, "Courses", 700.0)
    _charge(db, dec, "Marché", 100.0)
    (row,) = _suggest(client, token, dec)
    assert (row["budget"], row["average"]) == (800.0, 983.33)
    assert (row["charge_id"], row["charge_amount"]) == (courses.id, 700.0)  # le changement ira sur la plus grosse ligne
    assert [m["actual"] for m in row["months"]] == [820.0, 910.0, 1220.0]  # du plus ancien au plus récent


def test_single_exceptional_month_suggests_nothing(client, db):
    token, g, (sep, oct_, nov, dec) = _setup(client, db, MONTHS)
    for m, spent in ((sep, 580.0), (oct_, 610.0), (nov, 1300.0)):    # octobre : +10 € seulement, pas un dépassement
        _charge(db, m, "Courses", 600.0)
        _tx(db, m, f"t{m.month}", "EPICERIE CENTRE", amount=spent, category="Alimentation")
    _charge(db, dec, "Courses", 600.0)
    assert _suggest(client, token, dec) == []


def test_already_raised_budget_and_installments(client, db):
    token, g, (sep, oct_, nov, dec) = _setup(client, db, MONTHS)
    for m in (oct_, nov):
        _charge(db, m, "Courses", 600.0)
        _tx(db, m, f"t{m.month}", "EPICERIE CENTRE", amount=900.0, category="Alimentation")
        _charge(db, m, "Poussette", 40.0, category="Bébé", installments_total=4, installments_left=2)
        _tx(db, m, f"b{m.month}", "PUERICULTURE DEMO", amount=150.0, category="Bébé")
    _charge(db, dec, "Courses", 900.0)                                  # déjà à la moyenne : rien à proposer
    _charge(db, dec, "Poussette", 40.0, category="Bébé", installments_total=4, installments_left=1)
    (row,) = _suggest(client, token, dec)
    assert (row["category"], row["average"], row["charge_id"]) == ("Bébé", 150.0, None)   # pas de ligne simple à monter
    assert _suggest(client, token, sep) == []                                               # pas d'historique
