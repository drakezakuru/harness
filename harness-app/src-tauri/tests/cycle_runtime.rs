#![cfg(unix)]

use std::collections::HashMap;
use std::fs;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use harness_desktop_lib::cycle::{CycleFolder, CycleFollow, CycleSupervisor, SidecarLaunch};
use harness_desktop_lib::ipc::{BridgeEvent, InvokeResult};
use harness_desktop_lib::runner::redact_value;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use uuid::Uuid;

// A synthetic peer, not a model: it uses the real JSONL shape and never accesses a network.
const SIDECAR: &str = r#"
import json, os, sys, time

mode = sys.argv[1]
now = '2026-12-02T12:00:00.000Z'
cycle = session = None
sequence = 0
first = None

def send(row):
    print(json.dumps(row, ensure_ascii=False, separators=(',', ':')), flush=True)

def reply(req, result, cmd=None):
    send(dict(v=1, id=req['id'], cmd=cmd or req['cmd'], ok=True, result=result))

def event(name, **fields):
    global sequence
    sequence += 1
    row = dict(v=1, event=name, event_id=f'ev-{sequence}', seq=sequence,
               cycle=cycle, session=session, ts=now, agent='root', **fields)
    send(row)
    return row

send(dict(v=1, event='ready', event_id='ready-fixture', ts=now,
          sidecar_version='1.0.0', capabilities=['start', 'steer', 'stop']))
with open('sidecar.pid', 'w') as f:
    f.write(str(os.getpid()))
for line in sys.stdin:
    req = json.loads(line)
    assert req['v'] == 1 and isinstance(req['id'], str)
    cmd = req['cmd']
    if cmd == 'start':
        assert req['workspace'] == os.getcwd() and req['folder_token'].startswith('sha256:')
        assert req['network'] == 'denied' and req['role'] == 'lead'
        assert req['deadline'] == {'kind': 'minutes', 'minutes': 1}
        cycle = req['cycle']
        session = 'synthetic-session'
        if mode == 'slow-start':
            # A frozen interpreter on a slow or emulated machine can take
            # longer than the generic command budget to answer `start`.
            time.sleep(17)
        if req['resume']:
            assert req['session'] == session
            sequence = 40
            reply(req, dict(cycle=cycle, session=session))
            event('cycle.resumed', from_step=3, stage=None, step=3)
        else:
            assert req['session'] is None
            if mode == 'rich':
                print('not-json', flush=True)
                print('x' * 65536, flush=True)
                # Must neither consume the start request nor publish this payload.
                reply(req, dict(cycle='impostor', session='wrong'), cmd='steer')
            reply(req, dict(cycle=cycle, session=session))
            first = event('cycle.started', goal=req['goal'], step=0)
            if mode == 'rich':
                send(first)
                send(dict(first, goal='conflicting replay'))
                send(dict(first, cycle='different-cycle', seq=2, event_id='foreign'))
                event('plan.ready', plan_id='plan-1', summary='Change one fixture file', files_planned=['file.txt'], risks=[])
            elif mode == 'flood':
                for i in range(540):
                    event('step', step=i, action='inspect', phase='completed', note='synthetic')
        if mode == 'crash':
            sys.exit(23)
    elif cmd == 'plan.approve':
        assert req['plan_id'] == 'plan-1' and req['decision'] == 'approve'
        reply(req, dict(plan_id='plan-1', decision='approve'))
        event('plan.approved', plan_id='plan-1', decision='approve')
        sequence += 1
        send(dict(v=1, type='question', event_id=f'ev-{sequence}', seq=sequence,
                  cycleId=cycle, session=session, ts=now, agent='root', questionId='ask-1',
                  text='Select wording', options=['short', 'long'], default='short'))
    elif cmd == 'answer':
        assert req['question_id'] == 'ask-1' and req['option_id'] == 'short'
        reply(req, dict(question_id='ask-1', answered=True))
        event('question.answered', question_id='ask-1', answer='short', by='owner')
        event('permission.request', permission_id='permission-1', action='write file',
              reason='Synthetic request', risk='high', files=['file.txt'], expires_at='2099-01-01T00:00:00Z')
    elif cmd == 'permission':
        assert req['permission_id'] == 'permission-1' and req['decision'] == 'allow_once'
        reply(req, dict(permission_id='permission-1', decision='allow_once'))
        event('permission.resolved', permission_id='permission-1', decision='allow_once', by='owner')
        with open('file.txt', 'w') as target:
            target.write('approved edit\n')
        event('checkpoint', path='checkpoint.json', reason='write', durable=True, step=3)
        print('Bearer TESTONLY0123456789ABCDEF', file=sys.stderr, flush=True)
        print('safe fixture diagnostic', file=sys.stderr, flush=True)
    elif cmd == 'steer':
        first = req
        event('steer.accepted', request_id=req['request_id'], kind=req['kind'])
        if mode != 'rich':
            reply(req, dict(request_id=req['request_id']))
    elif cmd == 'limits.update':
        # Force two pending RPCs and return their replies in reverse order.
        assert first and first['cmd'] == 'steer' and req['limits'] == {'steps': 12}
        reply(req, dict(limits=req['limits']))
        reply(first, dict(request_id=first['request_id']))
    elif cmd == 'stop':
        if mode == 'stuck':
            time.sleep(60)
        else:
            assert req['target'] == 'cycle'
            event('stopping', mode=req['mode'], request_id=req['id'], target='cycle')
            reply(req, dict(mode=req['mode'], state='stopping'))
            event('stopped', reason='user', partial=True, aborted=False, effect='none', last_checkpoint={'step': 3})
    elif cmd == 'shutdown':
        reply(req, dict(ok=True))
        with open('shutdown.count', 'a') as f:
            f.write('1\n')
        break
    else:
        raise AssertionError(cmd)
"#;

// Exercise the production engine as a separate process using its dependency-injection seam.
// No installed wheel or model endpoint is needed; everything else is real Python sidecar code.
const REAL_SIDECAR: &str = r#"
import json, os, sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
sys.path.insert(0, os.path.join(sys.argv[2], "harness-remote", "src"))
from harness.config import parse
from harness.loop import Deps
from harness.model import ModelReply
from harness.sidecar import SidecarServer

class SyntheticModel:
    def __init__(self):
        self.actions = iter([
            ('finish', {'summary': 'Plan: edit fixture.txt only'}),
            ('ask_user', {'text': 'Use the fixture wording?'}),
            ('write', {'path': 'fixture.txt', 'content': 'approved fixture edit\n'}),
            ('finish', {'summary': 'Edited fixture.txt'}),
        ])

    def check(self):
        return True

    def complete(self, messages):
        action, params = next(self.actions)
        return ModelReply(text=json.dumps(dict(action=action, params=params)), input_tokens=12, output_tokens=3)

model = SyntheticModel()
cfg = parse(dict(workspace={'root': os.getcwd()}, session={'dir': sys.argv[3], 'checkpoint_every': 1}))
Path('sidecar.pid').write_text(str(os.getpid()))
raise SystemExit(SidecarServer(cfg, deps_factory=lambda _cfg, _cmd: Deps(model=model, approval_mode='careful')).serve())
"#;

struct Fixture(PathBuf);

impl Fixture {
    fn new() -> Self {
        let dir = std::env::temp_dir().join(format!("sqwidix-cycle-runtime-{}", Uuid::new_v4()));
        fs::DirBuilder::new().mode(0o700).create(&dir).unwrap();
        Self(dir)
    }
    fn folder(&self, index: u8) -> CycleFolder {
        let path = self.0.join(format!("folder-{index}"));
        fs::create_dir_all(&path).unwrap();
        let path = fs::canonicalize(path).unwrap();
        let digest = Sha256::digest(path.as_os_str().as_encoded_bytes());
        let prefix: String = digest[..8].iter().map(|byte| format!("{byte:02x}")).collect();
        CycleFolder { id: format!("00000000-0000-4000-8000-{index:012}"), path,
            token: format!("sha256:{prefix}") }
    }
    fn sessions(&self) -> PathBuf { self.0.join("sessions") }
}
impl Drop for Fixture {
    fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); }
}

fn interpreter() -> &'static str {
    ["/usr/bin/python3", "/usr/local/bin/python3", "/opt/homebrew/bin/python3"].into_iter()
        .find(|p| Path::new(p).is_file()).expect("native cycle test requires Python 3")
}

fn launch(mode: &str) -> SidecarLaunch {
    SidecarLaunch { executable: interpreter().into(), argv: vec!["-I".into(), "-u".into(), "-c".into(), SIDECAR.into(), mode.into()],
        env: HashMap::new(), redact: Arc::new(|v| redact_value(v, &HashMap::new())) }
}

fn map(value: Value) -> Map<String, Value> { value.as_object().unwrap().clone() }
fn frame(result: InvokeResult) -> Value { result.frames.into_iter().next().unwrap() }
fn start(cycle: &str, resume: bool) -> Map<String, Value> {
    map(json!({"cycle":cycle, "resume":resume, "goal":"Synthetic fixture with Bearer TESTONLY0123456789ABCDEF",
        "permission":"ask", "network":"denied", "role":"lead", "deadlineMinutes":1, "planBeforeEdit":true}))
}
fn grant(host: &CycleSupervisor, folder: &CycleFolder, start: &Map<String, Value>) {
    let draft = map(json!({"goal":start["goal"], "permission":start["permission"], "role":start["role"], "planBeforeEdit":start["planBeforeEdit"]}));
    assert_eq!(frame(host.grant(folder, &draft).unwrap())["folderToken"], folder.token);
}
async fn until(follow: &mut CycleFollow, name: &str) -> Value {
    tokio::time::timeout(Duration::from_secs(5), async {
        while let Some(frame) = follow.next().await.unwrap() {
            if frame["event"] == name { return frame; }
        }
        panic!("follow ended before {name}");
    }).await.unwrap_or_else(|_| panic!("timed out waiting for {name}"))
}

fn assert_reaped(path: &Path) {
    let pid: i32 = fs::read_to_string(path.join("sidecar.pid")).unwrap().parse().unwrap();
    // SAFETY: signal 0 only checks this synthetic child PID; no process receives a signal.
    assert_eq!(unsafe { libc::kill(pid, 0) }, -1, "sidecar PID {pid} still exists");
    assert_eq!(std::io::Error::last_os_error().raw_os_error(), Some(libc::ESRCH));
}

#[tokio::test]
async fn slow_cold_start_is_accepted_within_the_start_deadline() {
    let temp = Fixture::new();
    let folder = temp.folder(3);
    let host = CycleSupervisor::new(temp.sessions(), None);
    let params = start("slow-start", false);
    grant(&host, &folder, &params);
    let began = std::time::Instant::now();
    let result = host.start(folder.clone(), &params, launch("slow-start")).await.unwrap();
    assert!(began.elapsed() >= Duration::from_secs(16), "fixture must exceed the generic 15s budget");
    assert_eq!(frame(result)["session"], "synthetic-session");
    let mut follow = host.subscribe_follow(&folder, "slow-start", Some(0)).unwrap();
    assert_eq!(until(&mut follow, "cycle.started").await["cycle"], "slow-start");
    host.close().await;
    assert_reaped(&folder.path);
}

#[tokio::test]
async fn duplex_pipeline_replays_aliases_correlates_and_resumes() {
    let temp = Fixture::new();
    let folder = temp.folder(1);
    let wrong_folder = temp.folder(2);
    let emitted = Arc::new(Mutex::new(Vec::<BridgeEvent>::new()));
    let events = emitted.clone();
    let host = CycleSupervisor::new(temp.sessions(), Some(Arc::new(move |event| events.lock().unwrap().push(event))));
    let params = start("duplex", false);

    assert_eq!(host.start(folder.clone(), &params, launch("rich")).await.unwrap_err().code, "grant_missing");
    grant(&host, &folder, &params);
    let mut changed = params.clone();
    changed.insert("goal".into(), json!("different goal"));
    assert_eq!(host.start(folder.clone(), &changed, launch("rich")).await.unwrap_err().code, "grant_stale");
    assert_eq!(frame(host.start(folder.clone(), &params, launch("rich")).await.unwrap())["session"], "synthetic-session");
    assert_eq!(host.start(folder.clone(), &params, launch("rich")).await.unwrap_err().code, "grant_missing");
    assert_eq!(host.check_owner(&wrong_folder, "duplex").unwrap_err().code, "unknown_folder");
    assert!(host.reserve_rollback(&folder, "duplex").is_err());
    let alias = CycleFolder { id: wrong_folder.id.clone(), ..folder.clone() };
    let another = start("different-run", false);
    grant(&host, &alias, &another);
    assert_eq!(host.start(alias, &another, launch("rich")).await.unwrap_err().code, "cycle_active");

    let mut follow = host.subscribe_follow(&folder, "duplex", Some(0)).unwrap();
    let started = until(&mut follow, "cycle.started").await;
    assert_eq!(started["seq"], 1);
    assert!(!started.to_string().contains("TESTONLY"));
    let plan = until(&mut follow, "plan.ready").await;
    assert_eq!(plan["seq"], 2);
    host.forward("cycle.planApprove", &folder, &map(json!({"cycle":"duplex","planId":"plan-1","planDecision":"approve"}))).await.unwrap();
    let question = until(&mut follow, "question").await;
    assert!(question.get("type").is_none() && question.get("cycleId").is_none());
    assert_eq!(question["question_id"], "ask-1");
    assert_eq!(question["options"][0], json!({"id":"short","label":"short"}));
    host.forward("cycle.answer", &folder, &map(json!({"cycle":"duplex","questionId":"ask-1","optionId":"short"}))).await.unwrap();
    until(&mut follow, "permission.request").await;
    let decision = |value| map(json!({"cycle":"duplex","permissionId":"permission-1","decision":value}));
    assert_eq!(host.forward("cycle.permission", &folder, &decision("allow_project")).await.unwrap_err().code, "invalid_request");
    let allowed = frame(host.forward("cycle.permission", &folder, &decision("allow_once")).await.unwrap());
    assert_eq!(allowed["type"], "permission.resolved");
    until(&mut follow, "checkpoint").await;
    assert_eq!(fs::read_to_string(folder.path.join("file.txt")).unwrap(), "approved edit\n");

    // Dropping a follow cancels only that consumer; controls still reach the same sidecar.
    let mut detached = host.subscribe_follow(&folder, "duplex", Some(8)).unwrap();
    let steering = map(json!({"cycle":"duplex","requestId":"steer-1","steerKind":"note","text":"Stay on task"}));
    let limits = map(json!({"cycle":"duplex","limitsJson":"{\"steps\":12}"}));
    let (steered, updated) = tokio::join!(host.forward("cycle.steer", &folder, &steering), async {
        until(&mut detached, "steer.accepted").await;
        drop(detached);
        host.forward("cycle.limitsUpdate", &folder, &limits).await
    });
    assert_eq!(frame(steered.unwrap())["request_id"], "steer-1");
    assert_eq!(frame(updated.unwrap())["limits"]["steps"], 12);

    host.forward("cycle.stop", &folder, &map(json!({"cycle":"duplex","stopMode":"graceful","reason":"stream_stop"}))).await.unwrap();
    let terminal = until(&mut follow, "stopped").await;
    assert!(follow.next().await.unwrap().is_none());
    assert_eq!(follow.terminal(), Some(terminal));
    let ((), ()) = tokio::join!(host.close(), host.close());
    assert_reaped(&folder.path);
    assert_eq!(fs::read_to_string(folder.path.join("shutdown.count")).unwrap(), "1\n");
    let stderr = host.diagnostic_rows(&folder, "duplex").unwrap();
    assert!(!stderr.join("\n").contains("TESTONLY"));
    assert!(stderr.iter().any(|line| line == "safe fixture diagnostic"));
    assert!(host.diagnostic_rows(&wrong_folder, "duplex").is_err());
    let emitted = emitted.lock().unwrap();
    assert_eq!(emitted.iter().filter(|e| matches!(e, BridgeEvent::Protocol { .. })).count(), 5);
    assert_eq!(emitted.iter().filter(|e| matches!(e, BridgeEvent::Cycle { envelope, .. } if envelope["event"] == "stopped")).count(), 1);
    assert!(!serde_json::to_string(&*emitted).unwrap().contains("safe fixture diagnostic"));

    let recovered = CycleSupervisor::new(temp.sessions(), None);
    let status = frame(recovered.status(std::slice::from_ref(&folder), Some("duplex")).unwrap());
    assert_eq!(status["resumable"], true);
    assert_eq!(status["state"], "stopped");
    assert!(!status.to_string().contains("TESTONLY"));
    let resume = start("duplex", true);
    let reservation = recovered.reserve_rollback(&folder, "duplex").unwrap();
    grant(&recovered, &folder, &resume);
    assert_eq!(recovered.start(folder.clone(), &resume, launch("rich")).await.unwrap_err().code, "workspace_busy");
    drop(reservation);
    grant(&recovered, &folder, &resume);
    recovered.start(folder.clone(), &resume, launch("rich")).await.unwrap();
    let mut replay = recovered.subscribe_follow(&folder, "duplex", Some(40)).unwrap();
    assert_eq!(until(&mut replay, "cycle.resumed").await["seq"], 41);
    recovered.close().await;
    assert_reaped(&folder.path);
}

#[tokio::test]
async fn slow_follow_is_bounded_and_crash_is_not_reported_as_success() {
    let temp = Fixture::new();
    let folder = temp.folder(1);
    let other = temp.folder(2);
    let host = CycleSupervisor::new(temp.sessions(), None);
    let params = start("flood", false);
    grant(&host, &folder, &params);
    host.start(folder.clone(), &params, launch("flood")).await.unwrap();
    let mut late = host.subscribe_follow(&folder, "flood", None).unwrap();
    host.forward("cycle.steer", &folder, &map(json!({"cycle":"flood","requestId":"after-flood","steerKind":"note","text":"Still responsive"}))).await.unwrap();
    assert_eq!(late.next().await.unwrap_err().code, "cursor_expired");
    let mut current = host.subscribe_follow(&folder, "flood", Some(541)).unwrap();
    assert_eq!(until(&mut current, "steer.accepted").await["seq"], 542);
    let crash = start("crash", false);
    grant(&host, &other, &crash);
    host.start(other.clone(), &crash, launch("crash")).await.unwrap();
    let mut ended = host.subscribe_follow(&other, "crash", None).unwrap();
    let terminal = until(&mut ended, "stopped").await;
    assert_eq!(terminal["reason"], "crash");
    assert_eq!(terminal["effect"], "unknown");
    assert_eq!(frame(host.status(&[other.clone()], Some("crash")).unwrap())["state"], "crashed");
    host.close().await;
    assert_reaped(&folder.path);
    assert_reaped(&other.path);
}

#[tokio::test]
async fn rust_duplex_runs_the_production_engine_with_an_offline_model() {
    let temp = Fixture::new();
    let folder = temp.folder(1);
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap().parent().unwrap();
    let argv = vec!["-I".into(), "-B".into(), "-u".into(), "-c".into(), REAL_SIDECAR.into(),
        root.join("harness/src").to_string_lossy().into_owned(), root.to_string_lossy().into_owned(),
        temp.sessions().to_string_lossy().into_owned()];
    let launch = SidecarLaunch { executable: interpreter().into(), argv,
        env: HashMap::from([(String::from("HOME"), temp.0.to_string_lossy().into_owned())]),
        redact: Arc::new(|v| redact_value(v, &HashMap::new())) };
    let host = CycleSupervisor::new(temp.sessions(), None);
    let target = folder.path.join("fixture.txt");
    fs::write(&target, "original\n").unwrap();
    let cycle = "offline-real-engine";
    let params = start(cycle, false);
    grant(&host, &folder, &params);
    host.start(folder.clone(), &params, launch).await.unwrap();
    let mut follow = host.subscribe_follow(&folder, cycle, None).unwrap();
    let plan = until(&mut follow, "plan.ready").await;
    assert_eq!(fs::read_to_string(&target).unwrap(), "original\n");
    host.forward("cycle.planApprove", &folder, &map(json!({"cycle":cycle,"planId":plan["plan_id"],"planDecision":"approve"}))).await.unwrap();
    let question = until(&mut follow, "question").await;
    host.forward("cycle.answer", &folder, &map(json!({"cycle":cycle,"questionId":question["question_id"],"text":"Yes, use the fixture wording."}))).await.unwrap();
    let request = until(&mut follow, "permission.request").await;
    assert_eq!(fs::read_to_string(&target).unwrap(), "original\n");
    host.forward("cycle.permission", &folder, &map(json!({"cycle":cycle,"permissionId":request["permission_id"],"decision":"allow_once"}))).await.unwrap();
    let finished = until(&mut follow, "finished").await;
    assert_eq!(finished["stop_reason"], "finish");
    assert_eq!(finished["partial"], false);
    assert_eq!(fs::read_to_string(&target).unwrap(), "approved fixture edit\n");
    // S133-13: the default simple profile keeps per-step snapshots in the session
    // directory and deliberately does not create a cycle ledger/writes.jsonl.
    assert!(!folder.path.join(".harness/cycles/offline-real-engine/writes.jsonl").exists());
    assert_eq!(frame(host.status(&[folder.clone()], Some(cycle)).unwrap())["state"], "completed");
    host.close().await;
    assert_reaped(&folder.path);
}

#[tokio::test]
async fn unresponsive_interrupt_is_reaped_and_does_not_affect_another_folder() {
    let temp = Fixture::new();
    let left = temp.folder(1);
    let right = temp.folder(2);
    let host = CycleSupervisor::new(temp.sessions(), None);
    for (folder, id, mode) in [(&left, "left", "stuck"), (&right, "right", "normal")] {
        let params = start(id, false);
        grant(&host, folder, &params);
        host.start(folder.clone(), &params, launch(mode)).await.unwrap();
    }
    let mut follow = host.subscribe_follow(&left, "left", None).unwrap();
    let stop = map(json!({"cycle":"left","stopMode":"interrupt"}));
    let (stop_result, crashed) = tokio::join!(host.forward("cycle.stop", &left, &stop), until(&mut follow, "stopped"));
    assert_eq!(stop_result.unwrap_err().code, "sidecar_unavailable");
    assert_eq!(crashed["reason"], "crash");
    assert_reaped(&left.path);
    let status = frame(host.status(&[left.clone(), right.clone()], Some("right")).unwrap());
    assert_eq!(status["state"], "running");
    host.close().await;
    assert_reaped(&right.path);
}
