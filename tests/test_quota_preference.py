"""Deterministic subscription-window and preference regressions."""
import os
import time
import unittest
from unittest.mock import patch

import test_routing_policy as fixtures
import quota_preference as qp
import routing_policy
import storage as st
import optimizer
import service


class PreferenceTests(unittest.TestCase):
  setUp = fixtures.RoutingPolicyTests.setUp
  tearDown = fixtures.RoutingPolicyTests.tearDown

  def test_stale_unknown_reset_and_tightest_window(self):
    weekly = {"usedPercent":10,"resetsAt":1000000 + 302400,"windowDurationMins":10080}
    short = {"usedPercent":50,"resetsAt":1000000 + 14400,"windowDurationMins":300}
    sample = {"status":"known","observed_at":1000000,"data":{"rateLimits":{"primary":weekly,"secondary":short}}}
    def read(now=1000000):
      return qp.signal("codex", "gpt-6.2-sol", sample, now)
    self.assertEqual((read()["headroom"],read()["surplus"]), (50,40))
    self.assertNotIn("headroom",read(1000301))
    with patch.dict(sample,ttl_seconds=60):
      self.assertNotIn("headroom",read(1000061))
    with patch.dict(sample["data"]["rateLimits"], secondary="bad"):
      self.assertNotIn("headroom",read())
    st.write(qp.FILE, {"override":"invalid"})
    self.assertEqual(qp.current()["mode"],"balanced")
    self.assertNotIn("headroom",read(999999))
    short["resetsAt"] = 999999
    self.assertNotIn("headroom",read())
    short["resetsAt"] = 1000030
    weekly.pop("resetsAt")
    self.assertNotIn("surplus",read())

  def test_independent_agy_pools(self):
    sample = {"status":"known","observed_at":1000,"data":{"windows":{
      "gemini-weekly":{"remaining_percent":0}, "3p-weekly":{"remaining_percent":81}}}}
    self.assertEqual(qp.signal("antigravity","gemini-4-neon-high",sample,1000)["headroom"],0)
    self.assertEqual(qp.signal("antigravity","claude-opus-5-5-high",sample,1000)["headroom"],81)
    self.assertFalse(qp.signal("antigravity","unknown",sample,1000))

  def test_external_deadline_ignores_official_schedule_but_respects_floor(self):
    with patch("quota_preference.time.time",return_value=1_000_000):
      pref = qp.configure("prefer","codex",None,20,expected_reset="1970-01-13T08:00:00+08:00")
      self.assertEqual(pref["expires_at"],1_036_800)
      self.assertEqual(pref["expiry_source"],"expected_reset")
      self.assertEqual(qp.current(1_036_800)["mode"],"shadow")
      service.quota.assert_not_called()
      for bad in ("1970-01-13T00:00", "1970-01-01T00:00Z", "2099-01-01T00:00Z"):
        with self.assertRaises(ValueError):
          qp.configure("prefer","codex",None,20,expected_reset=bad)
      with self.assertRaises(ValueError):
        qp.configure("prefer","codex",6,20,expected_reset="1970-01-13T00:00Z")
      self.assertEqual(qp.current(),pref)
    def candidate(name, rank, left):
      return {"action":"delegate","provider":name,"capability_tier":1,"preference_rank":rank,
              "expected_processed_tokens":100,"quota":{"remaining_percent":left,
              "subscription":{"pool":name,"headroom":left,"surplus":-35}}}
    a,b = candidate("claude",0,60), candidate("codex",1,65)
    self.assertIs(routing_policy.select([a,b],1,preference_settings=pref)[0],b)
    b["quota"]["subscription"]["headroom"]=20
    self.assertIs(routing_policy.select([a,b],1,preference_settings=pref)[0],a)

  def test_until_reset_uses_real_timestamp_or_rejects(self):
    now = time.time()
    service.quota.return_value = {"status":"known","observed_at":now,"data":{"rateLimits":{
      "primary":{"usedPercent":3,"windowDurationMins":10080,"resetsAt":now+3600}}}}
    actual = qp.configure("prefer","codex",None,None,until_reset=True)
    self.assertEqual(actual["expires_at"],now+3600)
    service.quota.return_value = {"status":"unknown"}
    with self.assertRaises(ValueError):
      qp.configure("prefer","codex",None,None,until_reset=True)
    self.assertEqual(qp.current(),actual)

  def test_expiry_clear_and_worker_refusal(self):
    with patch("quota_preference.time.time",return_value=10000):
      qp.configure("balanced",None,None,None)
      qp.configure("prefer","codex",48,20)
    self.assertEqual(qp.current(10000+48*3600-1)["pool"],"codex")
    self.assertEqual(qp.current(10000+48*3600)["mode"],"balanced")
    with patch.dict(os.environ,DELEGATE_WORKER="1"), self.assertRaises(ValueError):
      qp.configure("prefer","codex",6,20)
    with self.assertRaises(ValueError):
      qp.configure("prefer","codex",float("nan"),20)
    qp.configure("preserve","claude",24,None)
    self.assertEqual(qp.configure("clear",None,None,None)["mode"],"balanced")

  def test_only_comparable_workers_and_no_trial_override(self):
    def candidate(name,rank,left,delta):
      return dict(action="delegate",agent=name,provider=name,model=name,capability_tier=1,
                  preference_rank=rank,expected_processed_tokens=100,expected_parent_tokens=100,
                  quota={"remaining_percent":left,"subscription":{"pool":name,"headroom":left,"surplus":delta}})
    a = candidate("claude",0,60,0)
    b = candidate("codex",1,80,40)
    def select(mode):
      return routing_policy.select([a,b],1,preference_settings={"mode":mode,"pool":"codex","floor":20})
    self.assertIs(select("balanced")[0],a)
    self.assertIs(select("shadow")[0],a)
    self.assertEqual(select("shadow")[1]["quota_preference"]["suggested"],"codex")
    self.assertIs(select("prefer")[0],b)
    self.assertIs(select("surplus")[0],b)
    b["funding"] = "subscription"
    self.assertIs(routing_policy.select([a,b],1,preference_settings={"mode":"preserve","pool":"claude"})[0],b)
    with patch.dict(b["quota"]["subscription"], headroom=20):
      self.assertIs(select("prefer")[0], a)
    for field in ("expected_parent_tokens","expected_processed_tokens","capability_tier"):
      with patch.dict(b,{field:b[field]*2}):
        self.assertIs(select("prefer")[0],a)
    b["quota"]["subscription"]["headroom"]=5
    self.assertIs(select("surplus")[0],a)
    self.assertIs(select("prefer")[0],a)
    a["action"]="main"
    self.assertIs(select("surplus")[0],a)

  def test_actual_plan_keeps_pins_and_records_auto(self):
    qp.configure("prefer","codex",48,20)
    service.quota.return_value = {"status":"known","observed_at":time.time(),
      "data":{"rateLimits":{"primary":{"usedPercent":10,"windowDurationMins":10080,"resetsAt":time.time()+86400}}}}
    service.control("s","on",agents=["codex-reviewer"],strategy="balanced")
    auto = optimizer.plan("s",complexity="standard",estimated_main_tokens=80000)
    self.assertEqual(auto["route_comparison"]["quota_preference"]["suggested"],"codex")
    pinned = optimizer.plan("s",complexity="standard",requested_model="gpt-6.1-sol")
    self.assertEqual(pinned["route_comparison"]["quota_preference"]["mode"],"balanced")
