"""Planner zonder Home Assistant: prijzen in, plan uit. Draait met pytest of los."""
import importlib
import pathlib
import sys
import types
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "custom_components" / "alphaess_optimizer"

# Laad planner/optimizer/const zonder __init__.py (die importeert Home Assistant).
pkg = types.ModuleType("aopt")
pkg.__path__ = [str(PKG)]
sys.modules["aopt"] = pkg
planner = importlib.import_module("aopt.planner")

TZ = timezone(timedelta(hours=1))


def _raw(day: datetime, base: float):
    """Uurprijzen in Nord Pool-formaat: goedkoop 's nachts en midden op de dag, duur 's avonds."""
    out = []
    for h in range(24):
        st = day.replace(hour=h)
        v = base + (0.15 if 17 <= h <= 20 else 0.0) - (0.08 if 11 <= h <= 14 else 0.0)
        out.append({"start": st.isoformat(), "end": (st + timedelta(hours=1)).isoformat(),
                    "value": round(v, 4)})
    return out


def _input(**kw):
    day = datetime(2026, 11, 24, tzinfo=TZ)
    prices = planner.parse_nordpool_raw(_raw(day, 0.25) + _raw(day + timedelta(days=1), 0.26), TZ)
    base = dict(
        now=day.replace(hour=9, minute=7), prices=prices, soc_pct=30.0, capacity_kwh=18.6,
        ceiling_pct=98.0, floor_pct=4.4, power_kw=10.0, eta=0.95,
        load_weekday=planner.flat_profile(3500), load_weekend=planner.flat_profile(3500),
        discharged_today_kwh=0.0, regime="2026", energy_tax=0.0916, vat=1.21, fee_in=0.018,
        fee_out=0.018, netting_deduction=0.0248, wear=0.03, aggressiveness=5,
        backup_target_pct=40.0, backup_weight=1.0, tomorrow_known=True)
    base.update(kw)
    return planner.PlanInput(**base)


def test_uurprijzen_worden_kwartieren():
    day = datetime(2026, 11, 24, tzinfo=TZ)
    assert len(planner.parse_nordpool_raw(_raw(day, 0.2), TZ)) == 96


def test_plan_begint_bij_huidig_kwartier_en_dekt_horizon():
    r = planner.make_plan(_input())
    assert r["action"] in ("charge", "discharge", "balance", "hold")
    assert r["plan_quarters"][0][0].startswith("2026-11-24T09:00")
    assert r["horizon_until"].startswith("2026-11-26T00:00")
    assert len(r["plan_quarters"]) == 4 * (15 + 24)


def test_laadt_in_goedkoop_middagblok_en_ontlaadt_s_avonds():
    r = planner.make_plan(_input())
    acties = {q[0][11:16]: q[1] for q in r["plan_quarters"][:60]}
    assert any(acties[f"{h:02d}:{m:02d}"] == "charge" for h in range(11, 15) for m in (0, 15, 30, 45))
    assert all(acties[f"{h:02d}:00"] != "charge" for h in range(17, 21))


def test_geen_prijzen_geeft_balans():
    assert planner.make_plan(_input(prices=[]))["action"] == "balance"


def test_moment_tekst():
    nu = datetime(2026, 11, 24, 9, 7, tzinfo=TZ)
    assert planner.moment_text(None, None, None, nu) == "not planned"
    s = datetime(2026, 11, 25, 6, 0, tzinfo=TZ).isoformat()
    e = datetime(2026, 11, 25, 6, 30, tzinfo=TZ).isoformat()
    assert planner.moment_text(s, e, 55.2, nu) == "tomorrow 06:00–06:30 · 55%"


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)


def test_bms_laadlimiet_begrenst_alleen_laden():
    """Laden met 4 kW (koude accu), ontladen blijft 10 kW."""
    r10 = planner.make_plan(_input(soc_pct=10.0))
    r4 = planner.make_plan(_input(soc_pct=10.0, charge_power_kw=4.0))
    assert r10["charge_power_kw"] == 10.0 and r4["charge_power_kw"] == 4.0

    def stappen(r, actie):
        q = r["plan_quarters"]
        return [abs(b[2] - a[2]) for a, b in zip(q, q[1:]) if b[1] == actie]
    assert max(stappen(r4, "charge")) <= 4.0 / 4 * 0.95 / 18.6 * 100 + 0.2
    assert max(stappen(r10, "charge")) > 6
    # zwakker laden -> meer laadkwartieren nodig
    assert len(stappen(r4, "charge")) > len(stappen(r10, "charge"))


def test_bms_laadlimiet_boven_omvormer_telt_niet():
    r = planner.make_plan(_input(charge_power_kw=20.0))
    assert r["charge_power_kw"] == 10.0
    assert planner.make_plan(_input())["plan_quarters"] == r["plan_quarters"]


def test_plan_bands_volgt_actiewissels_en_middernacht():
    r = planner.make_plan(_input())
    pq, pb = r["plan_quarters"], r["plan_bands"]
    punten = [i for i in range(len(pq))
              if i == 0 or pq[i][1] != pq[i - 1][1] or pq[i][0][11:16] == "00:00"]
    assert len(pb) == len(punten) + 1
    assert any(pq[i][0][11:16] == "00:00" for i in punten)
    for b, i in zip(pb, punten):
        assert b["time"] == pq[i][0] and b[pq[i][1]] == 1
        assert sum(b[a] for a in ("charge", "discharge", "hold", "balance")) == 1
        assert b["soc"] == (r["soc_now"] if i == 0 else pq[i - 1][2])
    assert sum(pb[-1][a] for a in ("charge", "discharge", "hold", "balance")) == 0
    assert pb[-1]["time"] == r["horizon_until"] and pb[-1]["soc"] == pq[-1][2]
