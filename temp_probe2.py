import sys, os, json
sys.path.insert(0, r"E:\demo\AutoPilotKit\src")
import mihoyo_notes as mn
p = mn.NotesPoller(os.path.join(os.environ["APPDATA"], "AutoPilotKit"))
acc = p.list_accounts()[0]
data, uid = p._request_widget_note(acc["cookies"])
d = data.get("data") or {}
print("KEYS", sorted(d.keys()))
print("EXPEDITIONS", json.dumps(d.get("expeditions"), ensure_ascii=False))
print("TRANSFORMER", json.dumps(d.get("transformer"), ensure_ascii=False))
print("WEEK", json.dumps(d.get("week_active_progress"), ensure_ascii=False))
print("FULL_LEN", len(json.dumps(d, ensure_ascii=False)))
