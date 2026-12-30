#!/usr/bin/env python3
"""Portable client: SSH by default, explicit local transport, never a silent fallback.

SSH remains the default and unchanged: the endpoint path is the only part of the
remote command line and only trusted config values enter it. Local transport is an
explicit opt-in (config "transport": "local") for a Linux endpoint on this machine;
it runs the same endpoint as an argv list with shell=False. Both transports send the
byte-identical JSON envelope, so attachments and actor semantics do not vary.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('client.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run the client with Python 3.10 or newer; the beads.cmd and beads.sh wrappers take the interpreter from BEADS_PYTHON.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import datetime
import difflib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import re
import time
from pathlib import Path

CLIENT_VERSION = "0.1.0"
SOURCE_COMMIT = re.compile(r"^[0-9a-f]{40}$")


def _digest(path):
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()

def report(root=None, component="client"):
    root = Path(root or Path(__file__).resolve().parent)
    metadata = {"component": component, "version": CLIENT_VERSION,
                "source_commit": "unknown", "build_id": "unknown", "path": str(root)}
    try:
        manifest = json.loads((root / "provenance.json").read_text(encoding="utf-8"))
        if (isinstance(manifest, dict) and manifest.get("schema_version") == 1 and
                manifest.get("component") == "orchestra-kit" and
                manifest.get("version") == CLIENT_VERSION and
                isinstance(manifest.get("source_commit"), str) and
                (manifest["source_commit"] == "unknown" or
                 SOURCE_COMMIT.fullmatch(manifest["source_commit"])) and
                isinstance(manifest.get("build_id"), str) and manifest["build_id"] and
                isinstance(manifest.get("files"), dict) and manifest["files"] and
                all(isinstance(name, str) and Path(name).name == name and
                    name != "provenance.json" and isinstance(digest, str) and
                    re.fullmatch(r"[0-9a-f]{64}", digest) and
                    (root / name).is_file() and
                    _digest(root / name) == digest
                    for name, digest in manifest["files"].items())):
            metadata.update(source_commit=manifest["source_commit"],
                            build_id=manifest["build_id"])
    except (OSError, UnicodeError, ValueError, TypeError):
        pass
    return metadata

def line(metadata):
    return "Orchestra %s: version %s, source %s" % (
        metadata["component"], metadata["version"], metadata["source_commit"],
    )

ACTOR = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@/-]{0,95}')
HOST = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@-]*')
SERVER_PATH = re.compile(r'/[A-Za-z0-9_./-]+')
FILE_FLAGS = {'--body-file', '--design-file', '--file', '-f'}
TRANSPORTS = {'ssh', 'local'}   # anything else is refused: no fallback to a default
MAX_WIRE = 2_000_000
TIMEOUT = 150

def _endpoint_paths(config):
    endpoint,root = config.get('endpoint'),config.get('root')
    if any(not isinstance(x,str) or not SERVER_PATH.fullmatch(x) for x in (endpoint,root)):
        raise ValueError('Use absolute server paths without spaces')
    return endpoint,root

def _python(config):
    # One executable path only: flags or arguments here would become an unquoted command.
    value = config.get('python', 'python3')
    if not isinstance(value,str) or not value or value.startswith('-') or re.search(r'\s',value):
        raise ValueError('Configure "python" as one Python executable path without flags')
    return value

def _forced_command(config):
    """The optional ``"forced_command": true`` flag: strictly a JSON boolean.

    With it, the server's authorized_keys ``command=`` wrapper (ssh_forced_command.py)
    supplies ``--root`` itself and refuses every flag an ordinary remote command carries,
    so the client sends the endpoint path alone, to select the endpoint. A truthy string
    is refused rather than guessed, so a deployment never gets a command line it did not
    choose.
    """
    value = config.get('forced_command',False)
    if not isinstance(value,bool):
        raise ValueError('Configure "forced_command" as true or false')
    return value

def _ssh_argv(config):
    host = config.get('host')
    if not isinstance(host,str) or not HOST.fullmatch(host):
        raise ValueError('Host must be an SSH alias or user@host')
    # Both paths stay required in forced-command mode too: the wrapper fixes the root, but
    # the client config must still name the deployment it is talking to.
    endpoint,root = _endpoint_paths(config)
    if _forced_command(config):
        command = shlex.quote(endpoint)
    else:
        # The interpreter runs on the SERVER. A bare python3 is platform-python 3.6 on
        # RHEL 8, which cannot run the endpoint, and a host with no python3 on PATH fails
        # outright, so the config may name the deployment's own interpreter (an office
        # install prints its bundled one). No "python" key keeps python3 exactly
        # (kittrial-5bb.182).
        command = ' '.join(shlex.quote(x) for x in [_python(config),endpoint,'--root',root])
    return ['ssh','-o','BatchMode=yes','-o','ConnectTimeout=10',host,command],'SSH'

def _local_argv(config):
    # A local endpoint is a Linux Python script, so its paths stay absolute POSIX paths.
    endpoint,root = _endpoint_paths(config)
    return [_python(config),endpoint,'--root',root],'Local endpoint'

def _argv(config):
    if not isinstance(config,dict):raise ValueError('Client config must be a JSON object')
    transport = config.get('transport','ssh')
    if transport == 'ssh':return _ssh_argv(config)
    if transport == 'local':return _local_argv(config)
    raise ValueError(f'Unknown transport {transport!r}; use one of {sorted(TRANSPORTS)}')

def _attachments(args):
    attachments = {};converted = [];i = 0
    while i < len(args):
        token = args[i];flag = token.split('=',1)[0]
        if flag in FILE_FLAGS:
            if '=' in token: value = token.split('=',1)[1]
            else:
                i += 1
                if i >= len(args):raise ValueError('File flag needs a local path')
                value = args[i]
            if value == '-':raise ValueError('Use a local UTF-8 file for attachment input')
            key = str(len(attachments));attachments[key] = {'flag':flag,'text':Path(value).read_text(encoding='utf-8-sig')}
            converted.append('@attachment:'+key)
        else:converted.append(token)
        i += 1
    return converted,attachments

def _document_from_git(entry,repo):
    """kittrial-5bb.418: (entry with authority.sha256, document text) for --document-from-git.

    The entry's repo-document authority names the path and commit. The document is git's own object at
    that commit (never the working tree), refused unless it is a regular file (no symlink, submodule or
    tree), at most 1 MiB and UTF-8; its bytes are kept exactly (line endings, a byte-order mark). The
    client ships standalone, so http_client.py holds the same few lines."""
    authority=entry.get('authority') if isinstance(entry,dict) else None
    if not isinstance(authority,dict) or authority.get('type')!='repo-document' \
            or not isinstance(authority.get('path'),str) or not isinstance(authority.get('commit'),str):
        raise ValueError('--document-from-git needs an entry whose authority is a repo-document with a path and commit')
    path,commit=authority['path'],authority['commit']
    def git(*args):
        done=subprocess.run(['git','--no-optional-locks','-C',repo,*args],capture_output=True,timeout=30,
                            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if done.returncode:raise ValueError('git cannot read %s at %s' % (path,commit[:12]))
        return done.stdout
    found=[]
    for item in git('ls-tree','-z','--full-tree',commit,'--',path).split(b'\0'):
        meta,_,name=item.partition(b'\t')
        if item and name.decode('utf-8','replace')==path and len(meta.split())==3:found.append(meta.split())
    if len(found)!=1:raise ValueError('commit %s holds no file %s' % (commit[:12],path))
    mode,kind,obj=(part.decode('ascii','replace') for part in found[0])
    if kind!='blob' or mode not in ('100644','100755'):
        raise ValueError('%s at %s is not a regular file (git mode %s, %s)' % (path,commit[:12],mode,kind))
    data=git('cat-file','blob',obj)
    if len(data)>1024*1024:raise ValueError('the design document is %d bytes; the limit is 1 MiB' % len(data))
    try:text=data.decode('utf-8')
    except UnicodeDecodeError:raise ValueError('%s at %s is not UTF-8 text' % (path,commit[:12])) from None
    sha256=hashlib.sha256(data).hexdigest()
    if authority.get('sha256') not in (None,sha256):
        raise ValueError('authority.sha256 is not the sha256 of %s at %s (%s)' % (path,commit[:12],sha256))
    return dict(entry,authority=dict(authority,sha256=sha256)),text

def _git_document(repo,path,commit):
    """(data, None) for the regular file `path` at `commit`, else (None, reason): a design check's view."""
    def git(*args):
        done=subprocess.run(['git','--no-optional-locks','-C',repo,*args],capture_output=True,timeout=30,
                            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        return done.stdout if done.returncode==0 else None
    # Review of part 2 (N3): a checkout that does not hold the commit cannot check it: not checked, never a fail.
    if git('cat-file','-e',commit+'^{commit}') is None:return None,'commit-not-in-checkout'
    listing=git('ls-tree','-z','--full-tree',commit,'--',path)
    if listing is None:return None,'missing'
    found=[]
    for item in listing.split(b'\0'):
        meta,_,name=item.partition(b'\t')
        if item and name.decode('utf-8','replace')==path and len(meta.split())==3:found.append(meta.split())
    if len(found)!=1:return None,'missing'
    mode,kind,obj=(part.decode('ascii','replace') for part in found[0])
    if kind!='blob' or mode not in ('100644','100755'):return None,'not-a-regular-file'
    data=git('cat-file','blob',obj)
    if data is None:return None,'missing'
    return data,None

def _answer(reply):
    """The JSON an endpoint read or write answered, or its refusal raised as one sentence."""
    if not isinstance(reply,dict) or reply.get('returncode'):
        raise ValueError(server_text(str((reply or {}).get('stderr') or 'the endpoint refused'))[:500])
    return json.loads(reply.get('stdout') or 'null')

def _trace_command(args,config,project,actor,out):
    """kittrial-5bb.418: `trace --verify [--repo DIR] [--record | --payloads FILE]`; kittrial-5bb.425: `trace VIEW ...`.

    The one part of trace that needs a checkout (TRACEABILITY_DESIGN §5.1 step 4): for every accepted
    design.<scope> entry with a repo-document authority, read the file at its pinned commit from git's own
    object and compare its sha256 with the stored document's. `--record` files each result as an unverified
    report (`ref verify`); `--payloads FILE` writes them for `admin.py design-verify`, the trusted host route."""
    import tempfile
    if '--program' in args:
        # kittrial-5bb.453: the program view (PROGRAM_DESIGN.md section 5), the endpoint's `program` action; on this
        # route the readable areas are the key's projects, or any project for an operator's unbound key.
        if '--verify' in args:raise ValueError('trace --program and trace --verify are separate reads')
        answer=_answer(request(config,project,actor,[token for token in args if token!='--program'],'program'))
        text=json.dumps(answer,indent=2,ensure_ascii=False)+'\n'
        if out:Path(out).write_text(text,encoding='utf-8')
        else:sys.stdout.write(text)
        return 0
    if '--verify' not in args:
        # kittrial-5bb.425: every view is answered by the server's trace read; this is a convenience over it.
        answer=_answer(request(config,project,actor,list(args),'trace'))
        text=json.dumps(answer,indent=2,ensure_ascii=False)+'\n'
        if out:Path(out).write_text(text,encoding='utf-8')
        else:sys.stdout.write(text)
        return 0
    repo='.';record=False;payloads=None;i=0;rest=[token for token in args if token!='--verify']
    while i<len(rest):
        token=rest[i]
        if token=='--repo' and i+1<len(rest):repo=rest[i+1];i+=2
        elif token=='--record':record=True;i+=1
        elif token=='--payloads' and i+1<len(rest):payloads=rest[i+1];i+=2
        else:raise ValueError('trace --verify takes [--repo DIR] [--record | --payloads FILE]')
    if record and payloads:raise ValueError('trace --verify: --record or --payloads, not both')
    keys=[];offset=0
    while offset is not None:
        page=request(config,project,actor,['list','--limit','100','--offset',str(offset)],'ref')
        page=_answer(page)
        keys+=[item['key'] for item in page.get('items') or [] if str(item.get('key','')).startswith('design.')]
        offset=page.get('next_offset')
    results,items=[],[]
    for key in keys:
        entry=request(config,project,actor,['get',key],'ref')
        entry=_answer(entry)
        authority=((entry.get('record') or {}).get('authority')) or {}
        if authority.get('type')!='repo-document':
            results.append({'key':key,'checked':False,'why':'no accepted repo-document revision'})
            continue
        data,reason=_git_document(repo,authority['path'],authority['commit'])
        if reason=='commit-not-in-checkout':
            # Fetch the commit and run again; nothing is reported for it. (There is no dirty-checkout refusal:
            # every read is git's object at the pinned commit, never the working tree.)
            results.append({'key':key,'checked':False,'why':'commit %s is not in this checkout' % authority['commit'][:12]})
            continue
        observed=None
        if data is not None:
            observed=hashlib.sha256(data).hexdigest()
            try:data.decode('utf-8');reason='match' if observed==authority['sha256'] else 'mismatch'
            except UnicodeDecodeError:reason='not-utf8'
        payload={'schema_version':1,'key':key,'doc_sha256':authority['sha256'],'path':authority['path'],
                 'commit':authority['commit'],'observed_sha256':observed,
                 'result':'pass' if reason=='match' else 'fail','reason':reason}
        items.append(payload)
        row={'key':key,'checked':True,'result':payload['result'],'reason':reason}
        if record:
            handle=tempfile.NamedTemporaryFile('w',encoding='utf-8',suffix='.json',delete=False)
            with handle:handle.write(json.dumps(payload))
            try:
                answer=request(config,project,actor,['verify','--file',handle.name],'ref')
                row['recorded']=_answer(answer)
            finally:
                Path(handle.name).unlink(missing_ok=True)
        results.append(row)
    if payloads:
        Path(payloads).write_text(json.dumps({'items':items},indent=1)+'\n',encoding='utf-8')
    summary={'schema':'trace-verify-v1','checked':len(items),'passed':sum(1 for item in items if item['result']=='pass'),
             'failed':sum(1 for item in items if item['result']=='fail'),'results':results,
             'payloads':payloads,'recorded':record}
    text=json.dumps(summary,indent=2)+'\n'
    if out:Path(out).write_text(text,encoding='utf-8')
    else:sys.stdout.write(text)
    # 3: a check failed. 4 (review of part 2, n5): nothing was checked, so a CI step cannot pass silently.
    if summary['failed']:return 3
    return 4 if summary['checked']==0 else 0

def _design_document_args(args):
    """kittrial-5bb.418: `ref propose|revise --file entry.json --document-from-git [--repo DIR]`.

    Returns (args, document, temporary): the entry file is replaced by the entry with its repo-document
    `authority.sha256` filled in (a temporary file the caller removes), and the document is the text of
    the authority's path at its commit, read from git's own object (never the working tree)."""
    if '--document-from-git' not in args:
        return args,None,None
    import tempfile
    rest=[];repo='.';i=0
    while i<len(args):
        token=args[i]
        if token=='--document-from-git':
            i+=1;continue
        if token=='--repo' or token.startswith('--repo='):
            if '=' in token:repo=token.split('=',1)[1]
            else:
                if i+1>=len(args):raise ValueError('--repo needs a directory')
                repo=args[i+1];i+=1
            i+=1;continue
        rest.append(token);i+=1
    files=[n for n,token in enumerate(rest) if token in ('--file','-f') and n+1<len(rest)]
    if not rest or rest[0] not in ('propose','revise') or len(files)!=1:
        raise ValueError('--document-from-git goes with ref propose|revise --file entry.json')
    entry=json.loads(Path(rest[files[0]+1]).read_text(encoding='utf-8-sig'))
    entry,document=_document_from_git(entry,repo)
    handle=tempfile.NamedTemporaryFile('w',encoding='utf-8',suffix='.json',delete=False)
    with handle:handle.write(json.dumps(entry,ensure_ascii=False))
    rest[files[0]+1]=handle.name
    return rest,document,handle.name

def _wire(project,actor,args,action,path,document=None,*,review_payload=None):
    # Same actor rule as the endpoint, enforced here too: a rejected actor must not
    # reach the transport layer, and never reaches the server as a shell word.
    registering=action=='session' and args[:1]==['register']
    resuming=action=='session' and args[:1]==['resume']
    if registering or resuming:
        if not any(a=='--request-id' or a.startswith('--request-id=') for a in args):
            import uuid
            request_id=str(uuid.uuid4())
            print('Session request-id (reuse after an uncertain response): '+request_id,file=sys.stderr,flush=True)
            args=[*args,'--request-id',request_id]
        if registering:actor=actor or ''
    if not registering and (not isinstance(actor,str) or not ACTOR.fullmatch(actor)):
        raise ValueError('Supply a short contributor/session actor')
    if action=='coordinator' and args[:1]==['notes']:
        # Only this new namespace accepts -fPATH; existing command wires stay byte-identical.
        normalized=[]; position=0
        values={'--file','-f','--to','--request-id','--since','--timeout','--offset','--limit'}
        while position<len(args):
            token=args[position]
            if token in values and position+1<len(args):
                normalized.extend(args[position:position+2]);position+=2;continue
            if token.startswith('-f') and not token.startswith('-f=') and len(token)>2:
                normalized.extend(['-f',token[2:]])
            else:normalized.append(token)
            position+=1
        args=normalized
    if review_payload is not None:
        converted = [*args, '@attachment:0']
        attachments = {'0': {'flag': '--file', 'text': json.dumps(review_payload, ensure_ascii=False)}}
    elif action == 'find':
        # Find accepts literal arguments only. Unsupported file flags must reach
        # its closed parser without opening a local file in this standalone client.
        converted, attachments = list(args), {}
    elif action == 'lookup':
        # Transport --stdin locally as a bounded attachment so query text never enters argv.
        stdin_text = None
        cleaned = []
        for token in args:
            if token == '--stdin':
                if stdin_text is not None:
                    raise ValueError('Specify --stdin at most once')
                raw_in = sys.stdin.read(65537)
                if len(raw_in.encode('utf-8')) > 65536:
                    raise ValueError('Lookup query exceeds 64 KiB')
                stdin_text = raw_in
            else:
                cleaned.append(token)
        converted, attachments = _attachments(cleaned)
        if stdin_text is not None:
            key = str(len(attachments))
            attachments[key] = {'flag': '--file', 'text': stdin_text}
            converted.extend(['--file', '@attachment:' + key])
    else:
        converted,attachments = _attachments(args)
    if document is not None:
        # The design document's exact text (kittrial-5bb.418), never read through a text-mode file.
        key=str(len(attachments));attachments[key]={'flag':'--document','text':document}
        converted.append('@attachment:'+key)
    payload = {'project':project,'actor':actor,'action':action,'args':converted,'attachments':attachments}
    if path is not None:payload['path'] = path
    wire = json.dumps(payload,ensure_ascii=False)
    if len(wire) > MAX_WIRE:raise ValueError('Request exceeds 2 MB')
    return wire

#: The characters a terminal obeys and a server must not be able to send through the client's own
#: messages: the C0 controls except newline and tab, DEL and the C1 controls, the Unicode
#: bidirectional controls, and the line and paragraph separators (kittrial-5bb.241). Server text
#: that reached the terminal raw could rewrite the line it was shown on or reorder it; the client
#: is what every lane and office user runs, so it escapes them before printing.
TERMINAL_CONTROL = re.compile('[\x00-\x08\x0b-\x1f\x7f-\x9f'
                              '\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\u2028\u2029]')

def server_text(text):
    """``text`` from a server, with the characters a terminal obeys shown escaped.

    The ONE place server-supplied text passes through before the client prints it
    (kittrial-5bb.241): ``\\x1b`` for a C0 or C1 control other than newline and tab, which stay as
    they are, and ``\\u202e`` for a bidirectional control or a line/paragraph separator. Printable
    text comes back untouched, and the caller's own bound is applied BEFORE this, so the bounds
    (600 and 1000 characters) are unchanged.
    """
    if not text:
        return text or ''
    return TERMINAL_CONTROL.sub(lambda match: '\\x%02x'%ord(match.group())
                                if ord(match.group())<256 else '\\u%04x'%ord(match.group()),text)

def agent_key_ends_line(value):
    """Format the HTTP warning as one printable line for the command's stderr."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z); level=(warning|urgent)', value)
    if match is None:
        return None
    return 'Agent sign-in ends at %s (%s).' % match.groups()


#: What endpoint.py answers, and only that, when it was started by an interpreter too old for
#: it: exit 2, nothing on stdout, this one line (kittrial-5bb.191).
TOO_OLD=re.compile(r'(endpoint\.py needs Python 3\.10 or newer and was started with Python \d+\.\d+\.\d+ \([^\n]{0,400}\)\. '
                   r'Nothing was carried out\.)(?: ([^\n]{0,600}))?\n?')

#: The endpoint's own advice tail; under a forced command it contradicts the note below and is left out.
SET_PYTHON = 'Set "python"'

def _interpreter_refusal(returncode,stdout,stderr,config):
    """The endpoint's own sentence when it refused to start under an old interpreter, else None.

    That answer says nothing was carried out, so the client does not put "outcome may be
    uncertain" in front of it. With a confined key the interpreter is the one in the server's
    authorized_keys line, not this configuration's ``python``, and the advice says so.
    """
    found=TOO_OLD.fullmatch(stderr or '') if returncode==2 and not stdout else None
    if not found:return None
    if config.get('transport','ssh')=='ssh' and config.get('forced_command') is True:
        raw_tail=(found.group(2) or '').strip()
        tail=server_text(raw_tail)
        note=(' This key runs a forced command, so the interpreter is the one in its '
              'authorized_keys line on the server, not "python" in this configuration: ask the operator to '
              'print that line again (admin.py authorized-keys) with an interpreter of 3.10 or newer.')
        # The endpoint's own advice says to set "python" here; under a forced command that is
        # wrong (the key's authorized_keys line decides), so the note replaces it (kittrial-5bb.222).
        # The recogniser reads the RAW tail; the text printed is escaped (kittrial-5bb.241).
        if raw_tail.startswith(SET_PYTHON):
            return server_text(found.group(1))+note
        return server_text(found.group(1))+(' '+tail if tail else '')+note
    return server_text(stderr.strip())

def request(config,project,actor,args,action='bd',path=None):
    return _send(config,_wire(project,actor,args,action,path))

class UncertainResponse(RuntimeError):
    """The endpoint may already have applied the request."""


def _send(config,wire):
    """One request already on the wire (request, and a design document's propose or revise)."""
    argv,label = _argv(config)
    try:
        # A captured console child can still flash a window when the client is
        # launched by a GUI/agent on Windows. Preserve pipes and exit status.
        p = subprocess.run(argv,shell=False,input=wire,text=True,encoding='utf-8',capture_output=True,timeout=TIMEOUT,
                           creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    except subprocess.TimeoutExpired:
        raise UncertainResponse(f'{label} timed out; outcome may be uncertain. Inspect state; do not blindly retry mutations.') from None
    if p.returncode:
        too_old=_interpreter_refusal(p.returncode,p.stdout,p.stderr,config)
        if too_old:raise RuntimeError(f'{label}: {too_old}')
        raise UncertainResponse(f'{label} failed ({p.returncode}); outcome may be uncertain. {server_text(p.stderr[:1000])}')
    try:return json.loads(p.stdout)
    except json.JSONDecodeError:raise UncertainResponse('Invalid endpoint response; inspect state before retrying.') from None

# Capability subcommands answered by the coordination endpoint (.60 slices 1a/1b, and the
# lookup-miss log `misses`, kittrial-5bb.77); lookup, resolve and index stay in the client
# and never need a config. `check` runs in the client too, but reads the records (and
# with --record posts `verify`) through the endpoint.
CAPABILITY_ENDPOINT = ('find', 'get', 'list', 'propose', 'revise', 'propose-alias', 'verify', 'misses')

def _capabilities_module():
    """capabilities.py from this client's own directory, loaded by path, or None.

    An unrelated `capabilities` module elsewhere on sys.path is never used, and loading
    leaves no __pycache__ beside the client: the lookup writes nothing.
    """
    import importlib.util
    module_path = Path(__file__).resolve().parent/'capabilities.py'
    if not module_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location('orchestra_capabilities', module_path)
    module = importlib.util.module_from_spec(spec)
    write_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = write_bytecode
    return module

def _load_sibling_waiting(module_path):
    """A sibling ``waiting.py`` loaded by path under a name of its own, bytecode off.

    Used only when an unrelated ``waiting`` module shadows the sibling on ``sys.path``:
    the file beside the client is what the client means, never the other module.
    """
    import importlib.util
    if not module_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location('orchestra_waiting', module_path)
    module = importlib.util.module_from_spec(spec)
    write_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = write_bytecode
    return module

def _waiting_module():
    """``waiting.py`` from this client's own directory, or None for the inlined copy.

    A worker machine is handed ``client.py`` ON ITS OWN, so the wait logic cannot live
    only in the separate module; a stand-alone copy has no ``waiting.py`` beside it and
    uses :class:`_InlineWait` instead. When the sibling file IS there (the kit's own
    checkout and the kit's tests) that module is used, so inside the kit there is one
    implementation in play. An unrelated ``waiting`` module elsewhere on ``sys.path`` is
    never used: the sibling file must exist, and an import that resolved elsewhere is
    replaced by the sibling loaded by path.
    """
    sibling = Path(__file__).resolve().parent/'waiting.py'
    if not sibling.is_file():
        return None
    try:
        import waiting
    except ImportError:
        return _load_sibling_waiting(sibling)
    module_file = getattr(waiting,'__file__',None)
    if module_file and Path(module_file).resolve() == sibling:
        return waiting
    return _load_sibling_waiting(sibling)

class _InlineWait:
    """The wait view, fingerprint and poll loop, inlined so a stand-alone client can wait.

    A worker machine is handed ``client.py`` ON ITS OWN (docs/CLI_CONTRACT.md), but the
    wait logic of kittrial-5bb.285 lived only in ``waiting.py``, which such a copy does
    not have, so every stand-alone ``client.py wait`` failed with
    ``ModuleNotFoundError: No module named 'waiting'`` (kittrial-5bb.304). This class is
    the client's own copy of the projection, the fingerprint and the loop, used when no
    sibling ``waiting.py`` is present (:func:`_waiting_module`).

    It is a full implementation, not a silent degradation: a stand-alone client answers
    exactly what a kit client answers. ``waiting.py`` stays the module the endpoint and
    the kit's own tests use, and ``tests/test_standalone_client_wait.py`` drives both
    over one corpus of rows and fails if the view, the fingerprint, the bounds or the
    loop's answers differ, so the two copies cannot drift apart.
    """
    WAIT_SCHEMA = 'wait-v1'
    DEFAULT_INTERVAL = 300
    MIN_INTERVAL = 60
    DEFAULT_IDLE_MINUTES = 15
    IDLE_MINUTES_MIN, IDLE_MINUTES_MAX = 1, 10080
    EXIT_WORK = 0
    EXIT_TIMEOUT = 1
    EXIT_USAGE = 2
    EXIT_UNREACHABLE = 3
    MOVE_FIELDS = ('task', 'review_state', 'whose_move', 'next_actor',
                   'contribution_id', 'pending_review_items', 'open_items', 'blocking_items',
                   'checkpoint_at', 'newer_activity', 'newer_activity_marker',
                   'redelivered', 'guidance_version')
    #: The worker fingerprint's fields (kittrial-5bb.369): the caller's own checkpoint
    #: fields are dropped and the checkpoint-independent wait marker takes the marker's
    #: place. Kept identical to ``waiting.WORKER_MOVE_FIELDS``; the coordinator form keeps
    #: ``MOVE_FIELDS`` unchanged.
    # Ownership (including parent/sub-label authors) is resolved by the producer
    # of wait_newer_activity_marker; this projection must not reinterpret actors.
    WORKER_MOVE_FIELDS = ('task', 'review_state', 'whose_move', 'next_actor', 'owner', 'status',
                          'contribution_id', 'pending_review_items', 'redelivered',
                          'guidance_version', 'wait_newer_activity_marker')
    COORDINATOR_TRIGGERS = ('awaiting-review', 'awaiting-integration',
                            'checkpoint-to-coordinator', 'lane-quiet', 'empty-wake', 'needs-investigation',
                            'timer-due', 'agent-not-awake')
    OPTIONAL_TRIGGERS = ('empty-wake', 'needs-investigation', 'timer-due', 'agent-not-awake')
    #: kittrial-5bb.509: a pending not_before caps the sleep at the time remaining plus
    #: TIMER_WAKE_EPSILON, so the wait re-reads at the due instant; a re-poll while the
    #: reader's clock has not caught up runs no faster than TIMER_REPOLL_SECONDS.
    TIMER_WAKE_EPSILON = 1.0
    TIMER_REPOLL_SECONDS = 5.0
    EMPTY_WAKE_TRIGGER = 3
    LANE_FLAGS = ('your_move_idle', 'waiting_too_long', 'expect_by_passed', 'waits-unreadable')
    AWAITING_REVIEW_STATES = ('awaiting-review', 'legacy-review-ready')
    AWAITING_INTEGRATION_STATES = ('awaiting-integration', 'approved')
    FINGERPRINT = 'wait1:'
    DEFAULT_MAX_TIMEOUT = 3600
    DEFAULT_GIVE_UP_AFTER = 12 * 60 * 60
    DOUBLING_AFTER = 2
    WAIT_STATE_SCHEMA = 'wait-state-v1'
    WAIT_STATE_NAME = '.orchestra-wait-state.json'
    MAX_STATE_ITEMS = 100
    MAX_STATE_TEXT = 200
    MAX_STATE_LIST = 20
    MAX_STATE_BYTES = 64 * 1024
    _INSTANT = re.compile(r'^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})'
                          r'(?:\.(\d{1,6}))?(?:[Zz]|([+-])(\d{2}):?(\d{2}))$')
    _INSTANT_ADVICE = ('Invalid wait: --idle-since takes an ISO-8601 time with an offset '
                       '(for example 2026-10-17T15:00:00-04:00)')
    _EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)

    class Parser(argparse.ArgumentParser):
        def error(self, message):
            raise ValueError(message)

    class WaitUnreachable(Exception):
        """The service could not be reached, or did not answer a wait read (exit 3)."""

    class WaitRefused(Exception):
        """The endpoint reached but refused the read (exit 2)."""

    @staticmethod
    def _scalar(value):
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        return str(value)

    @staticmethod
    def normalize_item(item):
        if not isinstance(item, dict):
            return {}
        row = {name: _InlineWait._scalar(item.get(name)) for name in _InlineWait.MOVE_FIELDS}
        row['wait_newer_activity_marker'] = _InlineWait._scalar(item.get('wait_newer_activity_marker'))
        row['owner'] = _InlineWait._scalar(item.get('owner') if item.get('owner') is not None
                                           else item.get('assignee'))
        row['status'] = _InlineWait._scalar(item.get('status'))
        attention = item.get('attention')
        if isinstance(attention, dict):
            for name in ('open_items', 'blocking_items', 'checkpoint_at', 'newer_activity',
                         'newer_activity_marker', 'wait_newer_activity_marker',
                         'redelivered', 'pending_review_items'):
                if row.get(name) is None and name in attention:
                    row[name] = _InlineWait._scalar(attention.get(name))
        if not isinstance(row.get('pending_review_items'), int):
            pending = item.get('open_requests')
            if isinstance(pending, int):
                row['pending_review_items'] = pending
            else:
                ids = item.get('pending_request_ids')
                if isinstance(ids, (list, tuple)):
                    row['pending_review_items'] = len(ids)
        if row.get('contribution_id') is None:
            contribution = item.get('contribution')
            if isinstance(contribution, dict) and contribution.get('id') is not None:
                row['contribution_id'] = _InlineWait._scalar(contribution.get('id'))
        for name in ('newer_activity_by_others', 'newer_activity_own',
                     'newer_activity_fields', 'newer_activity_coverage', 'unresolved_directions',
                     'wake_summary'):
            if row.get(name) is None:
                value = item.get(name)
                if value is None and isinstance(attention, dict):
                    value = attention.get(name)
                row[name] = _InlineWait._scalar(value)
        return row

    @staticmethod
    def _fingerprinted(row):
        return {name: row.get(name) for name in _InlineWait.MOVE_FIELDS}

    @staticmethod
    def _worker_fingerprinted(row):
        return {name: row.get(name) for name in _InlineWait.WORKER_MOVE_FIELDS}

    @staticmethod
    def _canonical(value):
        return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)

    @staticmethod
    def _sorted_rows(rows):
        return sorted(rows, key=lambda row: (str(row.get('task') or row.get('lane') or ''),
                                             _InlineWait._canonical(row)))

    @staticmethod
    def digest(value):
        return _InlineWait.FINGERPRINT + hashlib.sha256(
            _InlineWait._canonical(value).encode('utf-8')).hexdigest()

    @staticmethod
    def fingerprint(items):
        return _InlineWait.digest(_InlineWait._sorted_rows(
            [_InlineWait._fingerprinted(_InlineWait.normalize_item(item))
             for item in items if isinstance(item, dict)]))

    @staticmethod
    def is_fingerprint(value):
        return bool(isinstance(value, str) and len(value) == len(_InlineWait.FINGERPRINT) + 64
                    and value.startswith(_InlineWait.FINGERPRINT)
                    and all(character in '0123456789abcdef'
                            for character in value[len(_InlineWait.FINGERPRINT):]))

    @staticmethod
    def state_path(config_path, project=None, actor=None, form='worker'):
        """The client's small wait cache beside its config (Python 3.6 syntax)."""
        if not config_path:
            return None
        directory = os.path.dirname(os.path.abspath(config_path))
        identity = '\x00'.join(str(value or '') for value in (project, actor, form))
        suffix = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:16]
        stem, extension = os.path.splitext(_InlineWait.WAIT_STATE_NAME)
        return os.path.join(directory, '%s-%s%s' % (stem, suffix, extension))

    @staticmethod
    def _state_value(value, depth=0):
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            return value[:_InlineWait.MAX_STATE_TEXT]
        if isinstance(value, (list, tuple)):
            if depth >= 4:
                return str(value)[:_InlineWait.MAX_STATE_TEXT]
            return [_InlineWait._state_value(item, depth + 1)
                    for item in list(value)[:_InlineWait.MAX_STATE_LIST]]
        text = str(value)
        return text[:_InlineWait.MAX_STATE_TEXT]

    @staticmethod
    def _state_row(row):
        return dict((name, _InlineWait._state_value(row[name])) for name in sorted(row))

    @staticmethod
    def read_state(path):
        """The state last written at ``path``, or ``None`` (a bad file is absent)."""
        if not path:
            return None
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                text = handle.read(_InlineWait.MAX_STATE_BYTES + 1)
            if len(text) > _InlineWait.MAX_STATE_BYTES:
                return None
            value = json.loads(text)
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
            return None
        if not isinstance(value, dict) or value.get('schema') != _InlineWait.WAIT_STATE_SCHEMA:
            return None
        remembered = value.get('fingerprint')
        if not _InlineWait.is_fingerprint(remembered):
            remembered = None
        items = value.get('items')
        if not isinstance(items, list):
            items = []
        items = [_InlineWait._state_row(item) for item in items[:_InlineWait.MAX_STATE_ITEMS]
                 if isinstance(item, dict)]
        return {'schema': _InlineWait.WAIT_STATE_SCHEMA,
                'fingerprint': remembered, 'items': items}

    @staticmethod
    def write_state(path, fingerprint, items):
        """Write the cache atomically; a failure is ignored so a wait never fails."""
        if not path or not _InlineWait.is_fingerprint(fingerprint) or not isinstance(items, list):
            return False
        payload = {'schema': _InlineWait.WAIT_STATE_SCHEMA, 'fingerprint': fingerprint,
                   'items': [_InlineWait._state_row(item)
                             for item in items[:_InlineWait.MAX_STATE_ITEMS]
                             if isinstance(item, dict)]}

        def encoded(value):
            return json.dumps(value, ensure_ascii=True, sort_keys=True,
                              separators=(',', ':'))

        try:
            text = encoded(payload)
        except (ValueError, TypeError):
            return False
        if len(text) > _InlineWait.MAX_STATE_BYTES:
            payload['items'] = []
            try:
                text = encoded(payload)
            except (ValueError, TypeError):
                return False
            if len(text) > _InlineWait.MAX_STATE_BYTES:
                return False
        temporary = '%s.%d.tmp' % (path, os.getpid())
        try:
            with open(temporary, 'w', encoding='utf-8') as handle:
                handle.write(text)
                handle.write('\n')
            os.replace(temporary, path)
        except (OSError, ValueError, TypeError, UnicodeError):
            try:
                if os.path.exists(temporary):
                    os.remove(temporary)
            except OSError:
                pass
            return False
        return True

    @staticmethod
    def _item_key(row):
        for name in ('task', 'lane'):
            if row.get(name) is not None:
                return str(row.get(name))
        return _InlineWait.digest(row)

    @staticmethod
    def _keyed_items(items):
        keyed = {}
        for item in items or []:
            if not isinstance(item, dict):
                continue
            key = _InlineWait._item_key(item)
            if key in keyed:
                number = 2
                while '%s#%d' % (key, number) in keyed:
                    number += 1
                key = '%s#%d' % (key, number)
            keyed[key] = _InlineWait._state_row(item)
        return keyed

    @staticmethod
    def changed_items(old_items, new_items):
        """Changed fields old -> new, and the items added and removed (item 6)."""
        old = _InlineWait._keyed_items(old_items)
        new = _InlineWait._keyed_items(new_items)
        tasks = []
        for key in sorted(set(old) & set(new)):
            fields = []
            for name in sorted(set(old[key]) | set(new[key])):
                before, after = old[key].get(name), new[key].get(name)
                if before != after:
                    fields.append({'field': name, 'old': before, 'new': after})
            if fields:
                tasks.append({'task': key, 'fields': fields})
        return {'tasks': tasks,
                'added': sorted(set(new) - set(old)),
                'removed': sorted(set(old) - set(new))}

    @staticmethod
    def parse_instant(text):
        """The epoch seconds of an ISO-8601 instant with an offset (Python 3.6 syntax)."""
        if not isinstance(text, str):
            raise ValueError(_InlineWait._INSTANT_ADVICE)
        match = _InlineWait._INSTANT.match(text.strip())
        if match is None:
            raise ValueError(_InlineWait._INSTANT_ADVICE)
        if match.group(8) is not None:
            hours, minutes = int(match.group(9)), int(match.group(10))
            if hours > 23 or minutes > 59:
                raise ValueError(_InlineWait._INSTANT_ADVICE)
            offset = datetime.timedelta(hours=hours, minutes=minutes)
            if match.group(8) == '-':
                offset = -offset
        else:
            offset = datetime.timedelta(0)
        fraction = match.group(7) or ''
        micro = int((fraction + '000000')[:6])
        try:
            moment = datetime.datetime(int(match.group(1)), int(match.group(2)),
                                       int(match.group(3)), int(match.group(4)),
                                       int(match.group(5)), int(match.group(6)), micro,
                                       tzinfo=datetime.timezone(offset))
        except (ValueError, OverflowError):
            raise ValueError(_InlineWait._INSTANT_ADVICE) from None
        return (moment - _InlineWait._EPOCH).total_seconds()

    @staticmethod
    def format_instant(epoch):
        """The ISO-8601 UTC spelling of an epoch; fractional only when it is there."""
        moment = _InlineWait._EPOCH + datetime.timedelta(seconds=float(epoch))
        if moment.microsecond:
            return moment.strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        return moment.strftime('%Y-%m-%dT%H:%M:%SZ')

    @staticmethod
    def _seconds(value):
        value = float(value)
        return int(value) if value.is_integer() else value

    @staticmethod
    def timeout_cap(base, max_timeout):
        cap = _InlineWait.DEFAULT_MAX_TIMEOUT if max_timeout is None else max_timeout
        return max(base, cap)

    @staticmethod
    def schedule_timeout(index, base, cap):
        if base <= 0:
            return 0
        if index <= _InlineWait.DOUBLING_AFTER:
            return base
        if index - _InlineWait.DOUBLING_AFTER > 62:
            return cap
        return min(base * float(2 ** (index - _InlineWait.DOUBLING_AFTER)), cap)

    @staticmethod
    def empty_returns(elapsed, base, cap):
        if base <= 0:
            return 0
        remaining = max(0.0, float(elapsed))
        count = 0
        index = 1
        while True:
            step = _InlineWait.schedule_timeout(index, base, cap)
            if step >= cap:
                if remaining >= step:
                    count += int(remaining // step)
                return count
            if remaining < step:
                return count
            remaining -= step
            count += 1
            index += 1

    @staticmethod
    def wait_command(prefix, fingerprint, idle_since, timeout,
                     interval=DEFAULT_INTERVAL, form='worker',
                     idle_minutes=DEFAULT_IDLE_MINUTES, max_timeout=None,
                     give_up_after=DEFAULT_GIVE_UP_AFTER, comments=False):
        parts = [prefix, 'wait']
        if form == 'coordinator':
            parts += ['--coordinator', '--idle-minutes', str(idle_minutes)]
            if comments:
                parts += ['--comments']
        parts += ['--interval', str(_InlineWait._seconds(interval))]
        if fingerprint:
            parts += ['--since', fingerprint]
        parts += ['--idle-since', idle_since, '--timeout',
                  str(_InlineWait._seconds(timeout))]
        if max_timeout is not None:
            parts += ['--max-timeout', str(_InlineWait._seconds(max_timeout))]
        if give_up_after != _InlineWait.DEFAULT_GIVE_UP_AFTER:
            parts += ['--give-up-after', str(_InlineWait._seconds(give_up_after))]
        return ' '.join(parts)

    @staticmethod
    def movement(items):
        return _InlineWait._sorted_rows([_InlineWait.normalize_item(item) for item in items or []
                                         if isinstance(item, dict)
                                         and item.get('whose_move') == 'you'])

    @staticmethod
    def _lane_not_before(item):
        """One item's lane ``not_before`` -- at the top level or in its attention block."""
        if not isinstance(item, dict):
            return None
        value = item.get('lane_not_before')
        if value is None:
            attention = item.get('attention')
            if isinstance(attention, dict):
                value = attention.get('lane_not_before')
        return value if isinstance(value, str) and value.strip() else None

    @staticmethod
    def _timer_rows(items, now_epoch):
        """The pending and the due timers of one worker read (kittrial-5bb.509).

        Kept identical to ``waiting._timer_rows``: the corpus test fails if the two
        copies drift. A not-yet-due timer is listed but never fingerprinted; a due one
        is one stable move row; a value that does not parse is skipped.
        """
        pending, due = [], []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            task = item.get('task')
            value = _InlineWait._lane_not_before(item)
            if task is None or not value:
                continue
            try:
                moment = _InlineWait.parse_instant(value)
            except ValueError:
                continue
            if moment > now_epoch:
                pending.append({'task': _InlineWait._scalar(task),
                                'not_before': _InlineWait._scalar(value)})
            else:
                due.append({'task': _InlineWait._scalar(task), 'whose_move': 'you',
                            'trigger': 'timer-due', 'not_before': _InlineWait._scalar(value)})
        pending.sort(key=lambda row: (str(row.get('not_before') or ''), str(row.get('task') or '')))
        due.sort(key=lambda row: str(row.get('task') or ''))
        return pending, due

    @staticmethod
    def _earliest_timer_epoch(view):
        """The earliest pending ``not_before`` of one wait read, as epoch seconds, or ``None``."""
        earliest = None
        for timer in view.get('timers') or []:
            if not isinstance(timer, dict):
                continue
            value = timer.get('not_before')
            if not isinstance(value, str) or not value:
                continue
            try:
                epoch = _InlineWait.parse_instant(value)
            except ValueError:
                continue
            if earliest is None or epoch < earliest:
                earliest = epoch
        return earliest

    @staticmethod
    def worker_view(items, now=None):
        rows = _InlineWait.movement(items)
        moment = datetime.datetime.now(datetime.timezone.utc) if now is None else now
        pending, due = _InlineWait._timer_rows(items, (moment - _InlineWait._EPOCH).total_seconds())
        if due:
            rows = _InlineWait._sorted_rows(list(rows) + due)
        view = {'schema': _InlineWait.WAIT_SCHEMA, 'form': 'worker', 'items': rows,
                'fingerprint': _InlineWait.digest(_InlineWait._sorted_rows(
                    [_InlineWait._worker_fingerprinted(row) for row in rows]))}
        if pending:
            view['timers'] = pending
        return view

    @staticmethod
    def _lane_row(lane, entry=None):
        if entry is None:
            return {'lane': _InlineWait._scalar(lane.get('lane')),
                    'actor': _InlineWait._scalar(lane.get('actor')),
                    'task': None, 'state': _InlineWait._scalar(lane.get('state')),
                    'waiting_on': _InlineWait._scalar(lane.get('waiting_on')),
                    'whose_move': None, 'next_actor': None, 'review_state': None,
                    'flags': sorted(set(lane.get('flag_tasks') or {}))}
        return {'lane': _InlineWait._scalar(lane.get('lane')),
                'actor': _InlineWait._scalar(lane.get('actor')),
                'task': _InlineWait._scalar(entry.get('task')),
                'state': _InlineWait._scalar(entry.get('state')),
                'waiting_on': _InlineWait._scalar(entry.get('waiting_on')),
                'whose_move': _InlineWait._scalar(entry.get('whose_move')),
                'next_actor': _InlineWait._scalar(entry.get('next_actor')),
                'review_state': _InlineWait._scalar(entry.get('review_state')),
                'flags': sorted(set(entry.get('flags') or []))}

    @staticmethod
    def _empty_wake_row(lane):
        return {'lane': _InlineWait._scalar(lane.get('lane')),
                'actor': _InlineWait._scalar(lane.get('actor')),
                'task': _InlineWait._scalar(lane.get('empty_wake_task')),
                'trigger': _InlineWait._scalar(lane.get('empty_wake_trigger')),
                'empty_wakes_24h': lane.get('empty_wakes_24h')
                if isinstance(lane.get('empty_wakes_24h'), int) else 0,
                'at': _InlineWait._scalar(lane.get('empty_wake_at'))}

    @staticmethod
    def _timer_row(lane, entry):
        """One due timer a coordinator must look at, reduced to stable fields (no age)."""
        return {'lane': _InlineWait._scalar(lane.get('lane')),
                'actor': _InlineWait._scalar(lane.get('actor')),
                'task': _InlineWait._scalar(entry.get('task')),
                'state': _InlineWait._scalar(entry.get('state')),
                'waiting_on': _InlineWait._scalar(entry.get('waiting_on')),
                'not_before': _InlineWait._scalar(entry.get('not_before'))}

    @staticmethod
    def _fault_row(lane, fault):
        return {'lane': _InlineWait._scalar(lane.get('lane')),
                'actor': _InlineWait._scalar(lane.get('actor')),
                'task': _InlineWait._scalar(fault.get('about_task') or fault.get('task')),
                'raised_on': _InlineWait._scalar(fault.get('task')),
                'state': 'needs-investigation', 'reason': _InlineWait._scalar(fault.get('reason')),
                'record': _InlineWait._scalar(fault.get('record')),
                'since': _InlineWait._scalar(fault.get('since')),
                'earlier': [_InlineWait._scalar(item.get('reason')) for item in fault.get('earlier') or []
                            if isinstance(item, dict)],
                'earlier_omitted': _InlineWait._count(fault.get('earlier_omitted'))}

    @staticmethod
    def _count(value):
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0

    @staticmethod
    def _not_awake_row(lane):
        return {'lane': _InlineWait._scalar(lane.get('lane')), 'actor': _InlineWait._scalar(lane.get('actor')),
                'reason': _InlineWait._scalar(lane.get('wake_reason')),
                'since': _InlineWait._scalar(lane.get('not_awake_since'))}

    @staticmethod
    def _not_awake_fingerprinted(row):
        out = {name: row.get(name) for name in ('lane', 'actor', 'reason')}
        if 'project' in row:
            out['project'] = row.get('project')
        return out

    @staticmethod
    def _fault_fingerprinted(row):
        return {name: row.get(name) for name in ('lane', 'actor', 'task', 'raised_on', 'record', 'since')}

    @staticmethod
    def coordinator_view(queue_items, lanes_payload):
        lanes = lanes_payload if isinstance(lanes_payload, dict) else {}
        triggers = {name: [] for name in _InlineWait.COORDINATOR_TRIGGERS}
        for item in queue_items or []:
            if not isinstance(item, dict):
                continue
            state = item.get('review_state') or item.get('work_state')
            if state in _InlineWait.AWAITING_REVIEW_STATES and item.get('contribution_id'):
                triggers['awaiting-review'].append(_InlineWait.normalize_item(item))
            elif state in _InlineWait.AWAITING_INTEGRATION_STATES:
                triggers['awaiting-integration'].append(_InlineWait.normalize_item(item))
        for lane in lanes.get('items') or []:
            if not isinstance(lane, dict):
                continue
            lane_flags = set()
            for name in _InlineWait.LANE_FLAGS:
                if lane.get(name):
                    lane_flags.add(name)
            lane_flags.update(name for name in (lane.get('flag_tasks') or {})
                              if name in _InlineWait.LANE_FLAGS)
            if lane_flags:
                row = _InlineWait._lane_row(lane)
                row['flags'] = sorted(lane_flags)
                triggers['lane-quiet'].append(row)
            for entry in lane.get('held') or []:
                if not isinstance(entry, dict):
                    continue
                addressed = (entry.get('state') == 'waiting-on-coordinator'
                             or entry.get('waiting_on') == 'coordinator'
                             or entry.get('next_actor') == 'coordinator')
                if addressed:
                    triggers['checkpoint-to-coordinator'].append(_InlineWait._lane_row(lane, entry))
                if entry.get('timer_due'):
                    triggers['timer-due'].append(_InlineWait._timer_row(lane, entry))
            fault = lane.get('needs_investigation')
            if isinstance(fault, dict):
                triggers['needs-investigation'].append(_InlineWait._fault_row(lane, fault))
            count = lane.get('empty_wakes_24h')
            if isinstance(count, int) and count >= _InlineWait.EMPTY_WAKE_TRIGGER:
                triggers['empty-wake'].append(_InlineWait._empty_wake_row(lane))
            if lane.get('agent_not_awake') is True:
                triggers['agent-not-awake'].append(_InlineWait._not_awake_row(lane))
        grouped = {name: _InlineWait._sorted_rows(rows) for name, rows in triggers.items()}
        flat = [dict(row, trigger=name) for name in _InlineWait.COORDINATOR_TRIGGERS
                for row in grouped[name]]
        fingerprinted = {name: _InlineWait._sorted_rows(
            [_InlineWait._fault_fingerprinted(row) if name == 'needs-investigation'
             else (_InlineWait._not_awake_fingerprinted(row) if name == 'agent-not-awake'
                   else _InlineWait._fingerprinted(row)) for row in rows])
            for name, rows in triggers.items() if rows or name not in _InlineWait.OPTIONAL_TRIGGERS}
        return {'schema': _InlineWait.WAIT_SCHEMA, 'form': 'coordinator', 'triggers': grouped,
                'items': flat, 'fingerprint': _InlineWait.digest(fingerprinted)}

    @staticmethod
    def parse_read_args(args):
        parser = _InlineWait.Parser(prog='wait', add_help=False)
        parser.add_argument('--coordinator', action='store_true')
        parser.add_argument('--idle-minutes', type=int, default=_InlineWait.DEFAULT_IDLE_MINUTES,
                            dest='idle_minutes')
        parser.add_argument('--since')
        parser.add_argument('--json', action='store_true')
        parsed = parser.parse_args(args)
        if not _InlineWait.IDLE_MINUTES_MIN <= parsed.idle_minutes <= _InlineWait.IDLE_MINUTES_MAX:
            raise ValueError('Invalid wait read: --idle-minutes must be %d..%d'
                             % (_InlineWait.IDLE_MINUTES_MIN, _InlineWait.IDLE_MINUTES_MAX))
        if parsed.since is not None and not _InlineWait.is_fingerprint(parsed.since):
            raise ValueError('Invalid wait read: --since takes a fingerprint this kit printed '
                             '(wait1:<64 hex>)')
        return parsed

    @staticmethod
    def parse_client_args(args):
        parsed = _wait_parser().parse_args(args)
        if parsed.interval < _InlineWait.MIN_INTERVAL:
            raise ValueError('Invalid wait: --interval must be at least %d seconds (the default is %d)'
                             % (_InlineWait.MIN_INTERVAL, _InlineWait.DEFAULT_INTERVAL))
        if parsed.timeout is not None and parsed.timeout < 0:
            raise ValueError('Invalid wait: --timeout must be zero or more seconds')
        if parsed.since is not None and not _InlineWait.is_fingerprint(parsed.since):
            raise ValueError('Invalid wait: --since takes a fingerprint this kit printed '
                             '(wait1:<64 hex>)')
        if parsed.comments and not parsed.coordinator:
            raise ValueError('Invalid wait: --comments belongs to --coordinator')
        if parsed.idle_since is not None:
            _InlineWait.parse_instant(parsed.idle_since)
        if parsed.max_timeout is not None and parsed.max_timeout <= 0:
            raise ValueError('Invalid wait: --max-timeout must be more than zero seconds')
        if parsed.give_up_after <= 0:
            raise ValueError('Invalid wait: --give-up-after must be more than zero seconds')
        if not _InlineWait.IDLE_MINUTES_MIN <= parsed.idle_minutes <= _InlineWait.IDLE_MINUTES_MAX:
            raise ValueError('Invalid wait: --idle-minutes must be %d..%d'
                             % (_InlineWait.IDLE_MINUTES_MIN, _InlineWait.IDLE_MINUTES_MAX))
        return parsed

    @staticmethod
    def read_args(options, since=None):
        args = []
        if options.coordinator:
            args += ['--coordinator', '--idle-minutes', str(options.idle_minutes)]
            if options.comments:
                args += ['--comments-others']
        if since is not None:
            args += ['--since', since]
        return args

    @staticmethod
    def run_wait(read, since=None, timeout=None, interval=DEFAULT_INTERVAL,
                 clock=None, sleep=None, form=None, idle_since=None, max_timeout=None,
                 give_up_after=DEFAULT_GIVE_UP_AFTER, command_prefix='client.py',
                 idle_minutes=DEFAULT_IDLE_MINUTES, now=None, state_file=None, fresh=False,
                 comments=False):
        clock = time.monotonic if clock is None else clock
        sleep = time.sleep if sleep is None else sleep
        form = form or 'worker'
        started = clock()
        polls = 0
        state = _InlineWait.read_state(state_file)
        previous = state.get('items') if state else []
        remembered = None if fresh or state is None else state.get('fingerprint')
        resumed = since if since is not None else remembered
        scheduled = idle_since is not None and timeout is not None
        if scheduled:
            idle_started = _InlineWait.parse_instant(idle_since)
            wall_now = time.time() if now is None else now
            idle_before = max(0.0, wall_now - idle_started)
            cap = _InlineWait.timeout_cap(timeout, max_timeout)

        def with_schedule(view, elapsed, reset):
            if not scheduled:
                return view
            fingerprint = view.get('fingerprint')
            if reset:
                fields = {
                    'next_timeout': _InlineWait._seconds(timeout),
                    'next_command': _InlineWait.wait_command(
                        command_prefix, fingerprint, _InlineWait.format_instant(wall_now + elapsed),
                        timeout, interval, form, idle_minutes, max_timeout, give_up_after,
                        comments),
                    'give_up': False,
                }
                return dict(view, **fields)
            idle_elapsed = idle_before + elapsed
            done = _InlineWait.empty_returns(idle_elapsed, timeout, cap)
            upcoming = _InlineWait.schedule_timeout(done + 1, timeout, cap)
            give_up = idle_elapsed >= give_up_after
            fields = {
                'next_timeout': _InlineWait._seconds(upcoming),
                'next_command': _InlineWait.wait_command(
                    command_prefix, fingerprint, idle_since, upcoming, interval, form,
                    idle_minutes, max_timeout, give_up_after, comments),
                'give_up': give_up,
            }
            if give_up:
                fields['message'] = ('checkpoint and stop: nothing has been your move since %s'
                                     % idle_since)
            return dict(view, **fields)

        def remember(view):
            if state_file is not None:
                _InlineWait.write_state(state_file, view.get('fingerprint'),
                                        view.get('items') or [])

        def with_changes(view):
            if state_file is None:
                return view
            return dict(view, changed=_InlineWait.changed_items(
                previous, view.get('items') or []))

        while True:
            polls += 1
            try:
                view = read()
            except _InlineWait.WaitUnreachable as error:
                return _InlineWait.EXIT_UNREACHABLE, {
                    'schema': _InlineWait.WAIT_SCHEMA, 'form': form,
                    'fingerprint': None, 'items': [],
                    'error': 'the service cannot be reached: %s' % str(error)[:240],
                    'polls': polls}
            except _InlineWait.WaitRefused as error:
                return _InlineWait.EXIT_USAGE, {
                    'schema': _InlineWait.WAIT_SCHEMA, 'form': form,
                    'fingerprint': None, 'items': [],
                    'error': str(error)[:300], 'polls': polls}
            if not isinstance(view, dict):
                return _InlineWait.EXIT_UNREACHABLE, {
                    'schema': _InlineWait.WAIT_SCHEMA, 'form': form,
                    'fingerprint': None, 'items': [],
                    'error': 'the service cannot be reached: it did not answer a wait read',
                    'polls': polls}
            if resumed is None:
                if view.get('items'):
                    answer = with_changes(with_schedule(
                        dict(view, polls=polls), clock() - started, reset=True))
                    remember(answer)
                    return _InlineWait.EXIT_WORK, answer
            elif view.get('fingerprint') != resumed:
                answer = with_changes(with_schedule(
                    dict(view, polls=polls), clock() - started,
                    reset=bool(view.get('items'))))
                remember(answer)
                return _InlineWait.EXIT_WORK, answer
            elapsed = clock() - started
            if timeout is not None and elapsed >= timeout:
                answer = with_schedule(dict(view, polls=polls, timed_out=True), elapsed,
                                       reset=False)
                remember(answer)
                return _InlineWait.EXIT_TIMEOUT, answer
            nap = interval if timeout is None else min(interval, max(0.0, timeout - elapsed))
            # A pending timer caps the sleep at the time remaining (kittrial-5bb.509): the
            # wait re-reads at the due instant, and the due row that read returns IS the
            # wake. The wall clock walks with the caller's monotonic clock (tests drive
            # both), and a re-poll while the reader's clock has not caught up never runs
            # faster than TIMER_REPOLL_SECONDS.
            earliest = _InlineWait._earliest_timer_epoch(view)
            if earliest is not None:
                wall_now = (time.time() if now is None else now) + (clock() - started)
                remaining = earliest - wall_now
                nap = min(nap, remaining + _InlineWait.TIMER_WAKE_EPSILON
                          if remaining > 0 else _InlineWait.TIMER_REPOLL_SECONDS)
            if nap <= 0:
                answer = with_schedule(dict(view, polls=polls, timed_out=True), elapsed,
                                       reset=False)
                remember(answer)
                return _InlineWait.EXIT_TIMEOUT, answer
            sleep(nap)

def _emit(code,stdout,stderr,out):
    """Same client-owned capture as the endpoint actions: UTF-8, LF, no BOM, and no
    file at all on a nonzero exit."""
    if out:
        if code == 0:
            with open(out,'w',encoding='utf-8',newline='') as capture:
                capture.write(stdout)
        sys.stderr.write(stderr);return code
    sys.stdout.write(stdout);sys.stdout.flush();sys.stderr.write(stderr);return code

def _wait_client_prefix(config_path,project,actor):
    """How this caller invokes the client, as the prefix of the printed ``next_command``.

    ``wait`` runs on the worker's machine, so the command it prints must name the same
    interpreter, client, config, project and actor this invocation used; otherwise an
    agent copying the line would wait on the wrong project. Paths are shell-quoted for
    POSIX, where the wait loop's examples live (a Windows wrapper is a process, not this
    one line, on that platform).
    """
    tokens = [sys.executable or 'python3',str(Path(__file__).resolve())]
    if config_path:
        tokens += ['--config',str(config_path)]
    if project:
        tokens += ['--project',str(project)]
    if actor:
        tokens += ['--actor',str(actor)]
    return ' '.join(shlex.quote(token) for token in tokens)


def _wait_parser(add_help=False):
    parser = _InlineWait.Parser(prog='wait', add_help=add_help)
    parser.add_argument('--coordinator', action='store_true')
    parser.add_argument('--idle-minutes', type=int, default=_InlineWait.DEFAULT_IDLE_MINUTES,
                        dest='idle_minutes')
    parser.add_argument('--interval', type=int, default=_InlineWait.DEFAULT_INTERVAL)
    parser.add_argument('--timeout', type=float, default=None)
    parser.add_argument('--since')
    parser.add_argument('--fresh', action='store_true')
    parser.add_argument('--comments', action='store_true')
    parser.add_argument('--idle-since')
    parser.add_argument('--max-timeout', type=float, default=None, dest='max_timeout')
    parser.add_argument('--give-up-after', type=float,
                        default=_InlineWait.DEFAULT_GIVE_UP_AFTER, dest='give_up_after')
    parser.add_argument('--json', action='store_true')
    # Local-only wake options (kittrial-5bb.588): checked on this machine between polls, they
    # never reach the server and add no request. _wait_command strips them before the shared wait
    # parser sees the arguments; they are declared here so --help lists them.
    parser.add_argument('--recheck-in', dest='recheck_in', metavar='DURATION',
                        help='return after DURATION (30s, 30m, 2h, 1d; at most 14d) as a local wake')
    parser.add_argument('--until-file', dest='until_file', metavar='PATH',
                        help='return when PATH exists (os.path.exists only; at most 1024 characters)')
    parser.add_argument('--until-exit', dest='until_exit', metavar='PID',
                        help='return when process PID no longer exists (checked, never signalled)')
    return parser


#: Local wake options of ``wait`` (kittrial-5bb.588).
LOCAL_RECHECK_MAX_SECONDS = 14 * 86400
LOCAL_PATH_MAX = 1024
LOCAL_SLICE_SECONDS = 1.0
_LOCAL_UNITS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}


def _local_duration(text):
    match = re.fullmatch(r'([0-9]{1,9})([smhd])', text or '')
    seconds = int(match.group(1)) * _LOCAL_UNITS[match.group(2)] if match else 0
    if not match or seconds <= 0 or seconds > LOCAL_RECHECK_MAX_SECONDS:
        raise ValueError('Invalid wait: --recheck-in takes a duration such as 30s, 30m, 2h or 1d, '
                         'more than zero and at most 14 days')
    return seconds


def _escape_path(text):
    """``text`` with every non-printable character shown as an escape (the path is untrusted)."""
    return ''.join(c if c.isprintable() else c.encode('unicode_escape').decode('ascii')
                   for c in text)


def _local_options(args):
    """Split the local wake options off ``args``: ``(rest, recheck, path, pid)``; ValueError refuses."""
    parser = _InlineWait.Parser(prog='wait', add_help=False, allow_abbrev=False)
    parser.add_argument('--recheck-in', dest='recheck_in')
    parser.add_argument('--until-file', dest='until_file')
    parser.add_argument('--until-exit', dest='until_exit')
    parsed, rest = parser.parse_known_args(args)
    recheck = None if parsed.recheck_in is None else (parsed.recheck_in, _local_duration(parsed.recheck_in))
    path = parsed.until_file
    if path is not None and (not path or len(path) > LOCAL_PATH_MAX or '\x00' in path):
        raise ValueError('Invalid wait: --until-file takes a path of 1 to %d characters' % LOCAL_PATH_MAX)
    pid = None
    if parsed.until_exit is not None:
        if not re.fullmatch(r'[0-9]{1,10}', parsed.until_exit) or int(parsed.until_exit) <= 0:
            raise ValueError('Invalid wait: --until-exit takes a process id, a positive whole number')
        pid = int(parsed.until_exit)
    return rest, recheck, path, pid


def _process_alive(pid, platform=None, _kill=os.kill, _ctypes=None):
    """Whether process ``pid`` still exists. It only checks; it never signals or ends anything.

    POSIX: ``kill(pid, 0)`` and nothing else (no such process: gone; not permitted: alive).
    Windows: OpenProcess + WaitForSingleObject(handle, 0) + CloseHandle; ``os.kill`` is never
    used there because on Windows it terminates the process.
    """
    if (sys.platform if platform is None else platform) != 'win32':
        try:
            _kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    if _ctypes is None:
        import ctypes as _ctypes
    kernel = _ctypes.windll.kernel32
    open_process = kernel.OpenProcess
    try:
        open_process.restype = _ctypes.c_void_p   # a 64-bit handle must not be cut to 32 bits
    except (AttributeError, TypeError):
        pass                                     # a test's fake kernel
    handle = open_process(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED
    if not handle:
        # Only ERROR_INVALID_PARAMETER (87) means there is no such process. Anything else
        # (5, access denied: a process this account may not open) means it exists, or that
        # we cannot tell: keep waiting rather than report an exit that did not happen.
        return kernel.GetLastError() != 87
    try:
        return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0: it has exited
    finally:
        kernel.CloseHandle(handle)


class _LocalWake(Exception):
    def __init__(self, kind, what):
        Exception.__init__(self, kind)
        self.kind = kind
        self.what = what


def _wait_command(args,config,project,actor,out,config_path=None,clock=None,sleep=None,
                  wall=None,exists=os.path.exists,alive=None):
    """``client.py wait``: block until something is the caller's move (kittrial-5bb.285).

    The blocking is HERE, in the client, because the harness that wakes a model holds the
    process; the endpoint is asked for one cheap read per poll (the ``wait`` action, one
    ``work`` read, the shared project lock of kittrial-5bb.281) and never for a blocking
    call, so the same read serves an agent over HTTP.

    The loop, the projection and the fingerprint are the sibling :mod:`waiting` when it is
    beside this client (the kit's own checkout and tests); a stand-alone ``client.py``
    has no such module and uses the inlined :class:`_InlineWait` copy instead, which
    ``tests/test_standalone_client_wait.py`` holds to ``waiting.py`` (kittrial-5bb.304).
    This function is only the transport around whichever of the two is in play.

    The exit codes are the task's: 0 something is the caller's move (rows and fingerprint
    on stdout), 1 the ``--timeout`` ran out, 2 the arguments or the endpoint refused, 3 the
    service could not be reached. ``--since FINGERPRINT`` is the state the caller already
    saw, so a restart whose read has not changed blocks instead of returning it again.
    """
    wait = _waiting_module() or _InlineWait
    clock = time.monotonic if clock is None else clock
    sleep = time.sleep if sleep is None else sleep
    alive = _process_alive if alive is None else alive
    try:
        args, recheck, until_path, until_pid = _local_options(args)
        options = wait.parse_client_args(args)
    except ValueError as error:
        sys.stderr.write('ValueError: %s\n' % error)
        return wait.EXIT_USAGE
    form = 'coordinator' if options.coordinator else 'worker'
    # The fingerprint the caller ALREADY has (--since, else the state file this client
    # keeps) is carried on the read itself (kittrial-5bb.397), so the endpoint can tell
    # a wake from a poll and record an empty one from the ONE read it already makes.
    # run_wait resolves ``resumed`` the same way; the two must not disagree.
    state_file = wait.state_path(config_path,project,actor,form)
    state = wait.read_state(state_file)
    remembered = None if options.fresh or state is None else state.get('fingerprint')
    resumed = options.since if options.since is not None else remembered
    endpoint_args = wait.read_args(options, resumed)
    # An endpoint older than this kit refuses the unknown ``--since`` on the READ. The
    # empty-wake log is additive, so the wait must still work there: fall back to exactly
    # the old request once, and keep that answer for the rest of this wait.
    plain_endpoint_args = wait.read_args(options, None)
    carries_since = endpoint_args != plain_endpoint_args
    accepts_since = {'value': carries_since}

    def read():
        try:
            result = request(config,project,actor,
                             endpoint_args if accepts_since['value'] else plain_endpoint_args,
                             'wait')
            if (carries_since and accepts_since['value'] and isinstance(result,dict)
                    and result.get('returncode')
                    and '--since' in (result.get('stderr') or '')):
                accepts_since['value'] = False
                result = request(config,project,actor,plain_endpoint_args,'wait')
        except (RuntimeError,ValueError,OSError) as error:
            # The transport said the service could not be reached: not a usage error.
            raise wait.WaitUnreachable(str(error)[:300]) from None
        if not isinstance(result,dict):
            raise wait.WaitUnreachable('the service did not answer a wait read')
        if result.get('returncode'):
            detail = (result.get('stderr') or '').strip().split('\n')[-1:] or ['the endpoint refused the wait read']
            raise wait.WaitRefused(server_text(detail[-1])[:300])
        try:
            return json.loads(result.get('stdout') or '')
        except (ValueError,TypeError) as error:
            raise wait.WaitUnreachable('Invalid wait response: %s' % str(error)[:200]) from None

    reads = {'n': 0}
    counted_read = read
    def read():
        reads['n'] += 1
        return counted_read()
    local = recheck is not None or until_path is not None or until_pid is not None
    started = clock()
    wall_start = time.time() if wall is None else wall

    def local_check():
        if recheck is not None and clock() - started >= recheck[1]:
            raise _LocalWake('time-reached', recheck[0])
        if until_path is not None and exists(until_path):
            raise _LocalWake('file-seen', _escape_path(until_path))
        if until_pid is not None and not alive(until_pid):
            raise _LocalWake('process-exited', str(until_pid))

    def local_sleep(seconds):
        # The poll's nap in slices of at most a second; the local conditions are looked at
        # between slices and cost no server request.
        local_check()
        left = float(seconds)
        while left > 0:
            step = min(LOCAL_SLICE_SECONDS, left)
            sleep(step)
            left -= step
            local_check()

    try:
        code,view = wait.run_wait(read,since=options.since,timeout=options.timeout,
                              interval=options.interval,
                              clock=clock,sleep=local_sleep if local else sleep,
                              form=form,
                              idle_since=options.idle_since,
                              max_timeout=options.max_timeout,
                              give_up_after=options.give_up_after,
                              command_prefix=_wait_client_prefix(config_path,project,actor),
                              idle_minutes=options.idle_minutes,
                              state_file=state_file,
                              fresh=options.fresh,
                              comments=options.comments)
        if local and code == wait.EXIT_TIMEOUT:
            # kittrial-5bb.588 r2 (S3): the server answered first and had nothing; a local
            # condition already true still wakes, even with --timeout 0 (no sleep ran).
            local_check()
    except _LocalWake as woke:
        moment = datetime.datetime.fromtimestamp(wall_start + (clock() - started),
                                                 datetime.timezone.utc)
        # The caller's own fingerprint goes back unchanged: a local wake is not news.
        view = {'schema': wait.WAIT_SCHEMA, 'form': form, 'fingerprint': resumed,
                'items': [], 'timed_out': False, 'polls': reads['n'],
                'local_wake': {'kind': woke.kind, 'what': woke.what,
                               'at': moment.strftime('%Y-%m-%dT%H:%M:%SZ')}}
        code = 0
    text = json.dumps(view,ensure_ascii=True,indent=2)+'\n'
    if out:
        # The wait result is a result at every exit code, so --out writes it too; a
        # failure to write it is the only usage error here.
        try:
            with open(out,'w',encoding='utf-8',newline='') as capture:
                capture.write(text)
        except OSError as error:
            sys.stderr.write('ValueError: --out: %s\n' % error)
            return wait.EXIT_USAGE
    else:
        sys.stdout.write(text)
    return code

DELIVERY_SSH_ONLY_HTTP = (
    "Delivered bundles are served over HTTP only; on the host transport, read the "
    "contribution's recorded delivery.path directly."
)


def _delivery_command():
    """``client.py delivery`` (kittrial-5bb.373).

    ``client.py`` is the SSH/local host-transport client; it answers the fixed sentence and
    reads nothing from disk (precision 4, s3-client-config). HTTP bundle metadata and verified
    downloads are served through ``http_client.py delivery``.
    """
    sys.stderr.write('ValueError: %s\n' % DELIVERY_SSH_ONLY_HTTP)
    return 2


def _capability(args,out):
    """Client-side, read-only capability lookup over the caller's own checkout.

    It never contacts the endpoint and needs no config, project or actor. The
    module is loaded from this client's own directory by path, so an unrelated
    `capabilities` module elsewhere on sys.path is never used; a standalone client
    copied without it gets a clear refusal instead.
    """
    module = _capabilities_module()
    if module is None:
        sys.stderr.write('ValueError: capability commands need capabilities.py from the same Orchestra kit '
                         'next to this client\n')
        return 2
    code,stdout,stderr = module.run(args)
    if out:
        # Same client-owned capture as the endpoint actions: UTF-8, LF, no BOM,
        # and no file at all on a nonzero exit.
        if code == 0:
            with open(out,'w',encoding='utf-8',newline='') as capture:
                capture.write(stdout)
        sys.stderr.write(stderr);return code
    sys.stdout.write(stdout);sys.stdout.flush();sys.stderr.write(stderr);return code

def _capability_lookup(args,config,project,actor,out):
    """`capability lookup` with --config/--project: the local .61 lookup plus the
    endpoint's records (.60 section 7).

    One endpoint `find`; every returned record's pointers are resolved live against the
    caller's own checkout (`live: resolved | missing | unknown`). The local result is
    never lost: if the endpoint cannot answer, the lookup still returns it, with
    `records_warning`. The output stays `capability-lookup-v1` with additive fields.
    """
    module = _capabilities_module()
    if module is None:
        return _capability(['lookup',*args],out)
    code,stdout,stderr = module.run(['lookup',*args])
    if code:
        return _emit(code,stdout,stderr,out)
    payload = json.loads(stdout)
    options = module._parser().parse_args(['lookup',*args])
    try:
        result = request(config,project,actor,['find',options.phrase,'--limit',str(options.limit)],'capability')
        if result['returncode']:
            raise RuntimeError((result.get('stderr') or '').strip().split('\n')[-1:] or ['endpoint refused'])
        found = json.loads(result['stdout'])
    except (RuntimeError,ValueError,OSError) as error:
        payload['records'] = []
        payload['records_warning'] = 'capability records unavailable: %s' % str(error)[:300]
        return _emit(0,json.dumps(payload,ensure_ascii=True,indent=2)+'\n',stderr,out)
    repo = module.open_repo(options.repo)

    def live(pointers):
        rows = []
        for pointer in pointers:
            resolved = module.resolve_pointer(repo,pointer,None).get('resolved')
            rows.append({'pointer':pointer,'live':{True:'resolved',False:'missing'}.get(resolved,'unknown')})
        return rows

    def annotate():
        records = []
        for match,items in (('exact',found.get('records') or []),('candidate',found.get('candidates') or [])):
            for item in items:
                records.append(dict(item,match=match,code=live(item.get('code') or []),
                                    tests=live(item.get('tests') or []),anchors=live(item.get('anchors') or [])))
        return records
    module._reset_parse_state()
    try:
        payload['records'] = module.with_parse_stack(annotate)
    finally:
        module._reset_parse_state()
    payload['records_found'] = bool(found.get('found'))
    payload['records_hint'] = found.get('hint')
    payload['records_coverage'] = found.get('coverage')
    return _emit(0,json.dumps(payload,ensure_ascii=True,indent=2)+'\n',stderr,out)

def _capability_validate(args,config,project,actor,out):
    """Validate propose payloads through the read-only endpoint, then resolve pointers locally."""
    module = _capabilities_module()
    if module is None:
        return _capability(['lookup'],out)
    if any(token in ('--help','-h') for token in args):
        return _emit(0,json.dumps({'schema_version':1,'contract':module.CONTRACT_VERSION,'command':'capability validate',
            'usage':'capability validate --file entry.json [--repo PATH]',
            'notes':['The file holds one propose payload or a list of propose payloads.',
                     'The endpoint runs the shared schema, requirement and current-key preflight without a lock or write.',
                     'The client resolves code, test and anchor pointers against --repo (default: current checkout).',
                     'All independent errors are reported with their field and a fix hint; invalid items still produce a result.'],
            'output':{'schema':'capability-validate-v1'},
            'exit_codes':{'0':'validation result or help JSON on stdout, including invalid payloads',
                          '2':'argument, JSON, repository or transport error on stderr; stdout is not written'}},indent=2)+'\n','',out)
    try:
        parser = module._Parser(prog='capability validate',add_help=False)
        parser.add_argument('--file',required=True);parser.add_argument('--repo',default='.')
        parser.add_argument('--json',action='store_true')
        options = parser.parse_args(args)
        repo = module.open_repo(options.repo)
        result = request(config,project,actor,['validate','--file',options.file],'capability')
        if result['returncode']:
            raise ValueError((result.get('stderr') or 'capability validation failed').strip())
        payload = json.loads(result['stdout'])
        module._reset_parse_state()
        try:
            def resolve_items():
                for item in payload.get('items') or []:
                    raw = item.pop('pointer_values')
                    pointers = []
                    for field in ('code','tests','anchors'):
                        values = raw.get(field) or []
                        if not isinstance(values,list):
                            continue
                        for pointer in values:
                            resolved = module.resolve_pointer(repo,pointer)
                            pointers.append(dict(resolved,field=field))
                            if resolved['resolved'] is False:
                                item['errors'].append({'field':field,
                                    'message':'%s does not resolve in --repo (%s)' % (pointer,resolved['reason']),
                                    'hint':'Add the file, symbol or heading, or correct the pointer.'})
                    item['pointers'] = pointers
                    item['valid'] = not item['errors']
                    item['state'] = 'draft' if item['valid'] else None
            module.with_parse_stack(resolve_items)
        finally:
            module._reset_parse_state()
        payload['valid'] = all(item['valid'] for item in payload['items'])
        payload['summary'] = {'items':len(payload['items']),
                              'valid':sum(item['valid'] for item in payload['items']),
                              'invalid':sum(not item['valid'] for item in payload['items']),
                              'errors':sum(len(item['errors']) for item in payload['items'])}
        payload['repo'] = {'git':repo['git'],'commit':repo['commit'],'dirty':repo['dirty']}
    except (ValueError,TypeError,OSError,RuntimeError) as error:
        sys.stderr.write('ValueError: %s\n' % error);return 2
    return _emit(0,json.dumps(payload,ensure_ascii=True,indent=2)+'\n',result.get('stderr') or '',out)


def _capability_check(args,config,project,actor,out):
    """`capability check --repo PATH [--key KEY]... [--record | --payloads FILE]` (.60 section 5.1).

    Runs where the code is. The recorded capabilities are paged from the endpoint
    (`capability list --pointers`), and every `code`, `tests` and `anchors` pointer of
    each one's current revision is resolved against the caller's checkout with the
    local resolver. Output is `capability-check-v1`; a missing pointer is a result, not
    an error. Nothing is written without `--record`.

    `--record` posts one `capability verify` per capability. It first refuses a checkout
    that is not at a full commit or has uncommitted or untracked changes. That refusal
    is a convenience only: what a reader concludes rests on who wrote the record, and a
    record posted here is always an unverified report. `--payloads FILE` writes the
    same payloads to a file and posts nothing, for `admin.py capability-verify`.
    """
    module = _capabilities_module()
    if module is None:
        return _capability(['lookup'],out)
    if any(token in ('--help','-h') for token in args):
        return _emit(0,json.dumps({'schema_version':1,'contract':module.CONTRACT_VERSION,'command':'capability check',
            'usage':'capability check [--repo PATH] [--key KEY]... [--source auto|ast|graphify] [--graph FILE] '
                    '[--max-graph-mb N] [--record | --payloads FILE]',
            'notes':['Needs --config, --project and --actor: the records are read from the endpoint.',
                     'Nothing is written without --record. A check recorded here is an unverified report; '
                     'an operator or listed verifier records a verified one with admin.py capability-verify '
                     'from a --payloads file.'],
            'output':{'schema':'capability-check-v1'},
            'exit_codes':{'0':'result or help JSON on stdout (a missing pointer is a result)',
                          '2':'validation/transport error on stderr; stdout is not written'}},indent=2)+'\n','',out)
    try:
        parser = module._Parser(prog='capability check',add_help=False)
        parser.add_argument('--repo',default='.');parser.add_argument('--key',action='append',default=[])
        parser.add_argument('--source',default='auto');parser.add_argument('--graph')
        parser.add_argument('--max-graph-mb',type=int,default=module.GRAPH_MB_DEFAULT)
        parser.add_argument('--record',action='store_true');parser.add_argument('--payloads')
        parser.add_argument('--json',action='store_true')
        options = parser.parse_args(args)
        if options.record and options.payloads:
            raise ValueError('use --record or --payloads FILE, not both')
        if options.payloads and (Path(options.payloads).is_symlink() or Path(options.payloads).is_dir()):
            raise ValueError('--payloads: refusing to write through a symbolic link or onto a directory')
        repo = module.open_repo(options.repo)
        writing = options.record or options.payloads
        if writing:
            status = module._git(repo['root'],['status','--porcelain']) if repo['commit'] else None
            if not repo['git'] or not repo['commit'] or status is None:
                raise ValueError('a check is recorded only from a git checkout at a full commit')
            if status.strip():
                raise ValueError('a check is recorded only from a clean checkout: commit or remove the '
                                 'uncommitted and untracked changes first')
        items = [];offset = 0
        while offset is not None:
            result = request(config,project,actor,['list','--state','all','--limit','100','--offset',str(offset),
                                                    '--pointers'],'capability')
            if result['returncode']:
                raise ValueError('capability records unavailable: %s'
                                 % ((result.get('stderr') or '').strip().split('\n') or ['endpoint refused'])[-1][:300])
            page = json.loads(result['stdout'])
            items.extend(page.get('items') or []);offset = page.get('next_offset')
        if any('record_sha256' not in item for item in items):
            raise ValueError('the endpoint kit does not support capability check (it predates capability '
                             'list --pointers)')
        unknown = sorted(set(options.key)-{item['key'] for item in items})
        if unknown:
            raise ValueError('unknown capability key(s): %s' % ', '.join(unknown[:5]))
        chosen = [item for item in items if item['state'] in ('accepted','draft-only')
                  and (not options.key or item['key'] in options.key)]
        source = 'graphify' if options.graph is not None and options.source == 'auto' else options.source

        def resolve_all():
            pointers = [pointer for item in chosen for name in ('code','tests','anchors') for pointer in item[name]]
            needs_graph = any(module.split_pointer(pointer)[1] == '::'
                              and not module.split_pointer(pointer)[0].endswith('.py') for pointer in pointers)
            available = source == 'graphify' or module.contained_file(repo['root'],module.DEFAULT_GRAPH) is not None
            index = module.build_index(repo,source,options.graph,options.max_graph_mb) \
                if needs_graph and source != 'ast' and available else None
            checked = []
            for item in chosen:
                results = []
                for pointer in dict.fromkeys(item['code']+item['tests']+item['anchors']):
                    row = module.resolve_pointer(repo,pointer,index)
                    results.append({'pointer':pointer,'resolved':row['resolved'],'basis':row['basis'],
                                    'reason':row['reason']})
                values = [row['resolved'] for row in results]
                passed = False if False in values else (True if values and all(v is True for v in values) else None)
                checked.append({'key':item['key'],'state':item['state'],'revision':item['revision'],
                                'record_sha256':item['record_sha256'],'passed':passed,'results':results})
            return checked,index
        module._reset_parse_state()
        try:
            checked,index = module.with_parse_stack(resolve_all)
        finally:
            module._reset_parse_state()
    except ValueError as error:
        sys.stderr.write('ValueError: %s\n' % error);return 2
    graphed = index is not None and index.code_source == 'graphify'
    stamp = __import__('time').strftime('%Y-%m-%dT%H:%M:%SZ',__import__('time').gmtime())
    payloads = {}
    if writing:
        for row in checked:
            if row['passed'] is None:
                row['recorded'] = 'not-recordable'
                continue
            built = (index.graph or {}).get('built_at_commit') if graphed else None
            payloads[row['key']] = {
                'schema_version':1,'key':row['key'],'revision':row['revision'],'record_sha256':row['record_sha256'],
                'commit':repo['commit'],'checked_at':stamp,'source':'graphify' if graphed else 'ast',
                'graph_built_at_commit':built if isinstance(built,str) and re.fullmatch(r'[0-9a-f]{7,64}',built) else None,
                'tool':{'name':'orchestra-capability-check','version':str(report(Path(__file__).resolve().parent,'client')['version'])[:40]},
                'results':[{'pointer':r['pointer'],'resolved':r['resolved'],'reason':r['reason']} for r in row['results']],
                'passed':row['passed']}
    warnings = list(index.warnings) if index is not None else []
    if options.payloads:
        # Written to a new private (0600) file beside the target and moved into place, so
        # the write never follows a link and never leaves a half-written or shared file.
        import os,tempfile
        target = Path(options.payloads)
        try:
            if target.is_symlink():
                raise OSError('refusing to write through a symbolic link')
            handle,name = tempfile.mkstemp(prefix='.'+target.name+'.',suffix='.tmp',dir=str(target.parent or '.'))
            try:
                with os.fdopen(handle,'w',encoding='utf-8',newline='') as stream:
                    stream.write(json.dumps({'schema_version':1,'items':list(payloads.values())},ensure_ascii=True,indent=2)+'\n')
                os.replace(name,str(target))
            except BaseException:
                try:os.unlink(name)
                except OSError:pass
                raise
        except OSError as error:
            sys.stderr.write('ValueError: --payloads: %s\n' % error);return 2
        for row in checked:
            row.setdefault('recorded','payload-written')
    elif options.record:
        import os,tempfile
        stopped = None
        for row in checked:
            if row['key'] not in payloads:continue
            if stopped:
                row['recorded'] = 'not-run';continue
            handle,name = tempfile.mkstemp(suffix='.json')
            try:
                with os.fdopen(handle,'w',encoding='utf-8',newline='') as target:
                    target.write(json.dumps(payloads[row['key']]))
                result = request(config,project,actor,['verify','--file',name],'capability')
                if result['returncode']:
                    row['recorded'] = 'refused'
                    row['refusal'] = ((result.get('stderr') or '').strip().split('\n') or ['endpoint refused'])[-1][:300]
                else:
                    answer = json.loads(result['stdout'])
                    row['recorded'] = 'already-recorded' if answer.get('reconciled') else 'recorded'
                    row['identity'] = answer.get('identity')
            except (RuntimeError,ValueError,OSError) as error:
                row['recorded'] = 'uncertain';stopped = str(error)[:300]
            finally:
                try:os.unlink(name)
                except OSError:pass
        if stopped:
            warnings.append('recording stopped: %s; re-run the same command to resume' % stopped)
    flat = [r['resolved'] for row in checked for r in row['results']]
    summary = {'capabilities':len(checked),'passed':sum(1 for row in checked if row['passed'] is True),
               'failed':sum(1 for row in checked if row['passed'] is False),
               'unknown':sum(1 for row in checked if row['passed'] is None),
               'pointers':{'resolved':flat.count(True),'missing':flat.count(False),'unknown':flat.count(None)}}
    if writing:
        summary['recorded'] = {name:sum(1 for row in checked if row.get('recorded') == name)
                               for name in sorted({row.get('recorded') for row in checked if row.get('recorded')})}
    payload = {'schema':'capability-check-v1','contract':module.CONTRACT_VERSION,'trust':module.TRUST,
               'repo':{'git':repo['git'],'commit':repo['commit'],'dirty':repo['dirty']},
               'index':{'code_source':'graphify' if graphed else 'ast','graph':index.graph if index is not None else None},
               'capabilities':checked,'summary':summary,'recording':'record' if options.record else
               ('payloads' if options.payloads else None),'warnings':warnings}
    return _emit(0,json.dumps(payload,ensure_ascii=True,indent=2)+'\n',
                 ''.join('warning: %s\n' % warning for warning in warnings),out)

#: The commands a contributor may run, one line each (kittrial-5bb.283): ``client.py help`` prints
#: this, an unknown command is answered with it, and the endpoint's refusal repeats it. The same
#: table lives in endpoint.py - a worker is handed this file on its own, so it must not import a
#: server-side module - and tests/test_endpoint_help.py keeps the two copies equal.
CONTRIBUTOR_COMMANDS = (
    ('brief TASK', 'the compact read of one task: its state, its newer activity, its checkpoint'),
    ('history TASK', "the task's comments and review records, newest first"),
    ('checkpoint TASK --file FILE', 'record where you are on a task, for the next run'),
    ('work', 'the tasks whose move is yours, and the ones you may claim'),
    ('owed [--actor ME]', 'the tasks whose move points at you, oldest first'),
    ('wait', 'block until something is your move, then print it and its fingerprint'),
    ('waiting ...', 'open waits, silent lanes and wait metrics, oldest first (--on-me, --all, --role, --metrics)'),
    ('find PHRASE [--kind KIND] [--task TASK] [--state open|all] [--limit N] [--cursor TOKEN] [--json]',
     'bounded, permission-first topic search in this project'),
    ('scores ...', 'per-lane and per-model agent scores, or record/void a claim check (--days, --lane, --model, --limit, --offset, --json)'),
    ('lookup [--file FILE | --stdin | --q TEXT | --id ID] [--kind KIND] [--limit N] [--cursor TOKEN] [--json]',
     'search project decisions, requirements and available owner facts before asking a person'),
    ('ready', 'the tasks nobody holds that you may claim'),
    ('files list|get|put ...', "a task's files over SSH: list them, get one by its sha256 into a folder, put one"),
    ('session register|resume|end', 'the actor session the endpoint keeps for you'),
    ('review TASK --file FILE', 'contribute a delivery, answer review items, or record a review'),
    ('delivery TASK [--contribution ID] [--out FILE]', 'fetch and verify a delivered bundle over HTTP'),
    ('handoff ...', 'hand a task to another actor, and read what the endpoint reconciled'),
    ('guidance get|ack', 'the worker guidance in force, and the acknowledgement of a version'),
    ('onboard', 'what a new worker is told about this project'),
    ('docs [NAME] [--json]', 'a kit document (plain text by default, or JSON envelope with --json; --status is JSON); read `docs start` and `docs worker-guide` first'),
    ('feedback add|list|correct', 'Orchestra feedback - about Orchestra itself, not about the project'),
    ('requirement ...', 'requirement records (the project owns these)'),
    ('requirements ...', 'requirement reads and owner answers'),
    ('ref ...', 'reference records'),
    ('interface ...', 'program interface records: list, get, propose, revise; web-coordinator acceptance'),
    ('trace VIEW [--scope SCOPE] [--offset N] [--limit N] [--generation G]',
     'the trace read, answered by the server: summary, requirements, tasks, tokens, decisions, designs, round'),
    ('trace --verify [--repo DIR] [--record | --payloads FILE]',
     "check each accepted design document against git at its pinned commit (verified, design-drift)"),
    ('trace --program [--offset N] [--limit N] [--idle-minutes N] [--requirements-offset N] [--interfaces-offset N]',
     "the program view of a program project: its areas, interfaces and requirements' coverage"),
    ('capability ...', 'capability records: find, get, list, validate, propose, revise, verify'),
    ('proposal ...', 'proposal records and their review'),
    ('standards ...', 'review standards register, drafts, waivers, and delivery sign-offs'),
    ('coordinator ...', 'the coordinator reads for this project'),
    ('refresh', 'refresh the cached export the reads are answered from'),
    ('view [NAME]', 'render one of the project views'),
    ('list', 'the tasks of the project'),
    ('show TASK', 'one task as the tracker holds it'),
    ('search TEXT', 'the tasks matching a search'),
    ('count', 'how many tasks match'),
    ('create ...', 'create a task'),
    ('update TASK ...', 'change a task'),
    ('close TASK', 'close a task'),
    ('reopen TASK', 'reopen a closed task'),
    ('comments TASK', 'the comments of a task'),
    ('comments add TASK --file FILE', 'add a comment'),
    ('dep ...', 'the dependencies of a task'),
    ('state ...', 'the state events of a task'),
    ('lint', 'check the tracker for problems'),
)

#: The two documents a new worker should read, named in every answer this module gives (the task
#: says both by name: kittrial-5bb.283).
DOCS_TO_READ_FIRST = ('docs start', 'docs worker-guide')

#: The sentence every answer about a command outside the contributor interface carries: the refusal
#: used to point a worker at the installation operator's own host tool (kittrial-5bb.283).
ADMIN_TOOL_NOTE = 'admin.py is for the installation operator on the server, not for workers'

#: What someone typing a name that is nearly a command probably meant. The two the task names, and
#: the spellings seen in the field; anything else falls back to difflib.
NEAREST_COMMANDS = {'briefing': 'brief TASK', 'workerguide': 'docs worker-guide',
                    'worker-guide': 'docs worker-guide', 'workersguide': 'docs worker-guide'}

#: The actions the client dispatches itself; every other name in the table above is passed to the
#: endpoint. The dispatch in main() is written in terms of this tuple, and a test holds every one of
#: its names to a line of the table, so the help cannot fall behind the commands (kittrial-5bb.283).
CLIENT_ACTIONS = ('brief','history','checkpoint','onboard','docs','session','handoff','review','delivery','work',
                  'owed','wait','waiting','find','scores','lookup','feedback','requirement','requirements','ref','capability','interface','proposal','guidance',
                  'standards','coordinator')


def contributor_command_names():
    """The first word of every command in the table: what a contributor may type."""
    return tuple(dict.fromkeys(usage.split()[0] for usage, _text in CONTRIBUTOR_COMMANDS))


def nearest_contributor_command(name):
    """The command ``name`` probably meant, or ``None`` (kittrial-5bb.283).

    The names people actually mistype are answered from the table above; anything else is matched
    against the command names, so a near miss still gets an answer rather than silence.
    """
    if name in NEAREST_COMMANDS:
        return NEAREST_COMMANDS[name]
    close = difflib.get_close_matches(name, sorted(contributor_command_names()), n=1, cutoff=0.6)
    return close[0] if close else None


def contributor_help_text(unknown=None):
    """The answer a contributor gets: the commands it may run, and the two documents to read.

    ``unknown`` is the command someone typed that is not one of them; the answer then names the
    nearest command when there is one, and always says where admin.py belongs (kittrial-5bb.283).
    """
    lines = []
    if unknown is None:
        lines.append('The commands a contributor may run, one line each:')
    else:
        lines.append('%r is outside the contributor interface. The commands a contributor may run, '
                     'one line each:' % unknown)
    lines += ['  %s - %s' % (usage, text) for usage, text in CONTRIBUTOR_COMMANDS]
    lines.append('')
    lines.append('Read %s and %s first.' % DOCS_TO_READ_FIRST)
    if unknown is not None:
        nearest = nearest_contributor_command(unknown)
        if nearest is not None:
            lines.append('Did you mean `%s`?' % nearest)
    lines.append(ADMIN_TOOL_NOTE + '.')
    return '\n'.join(lines)


# Copy of work.py:502-507 and its constants at 213-218; client.py stays standalone.
HELP_TOKENS = ('-h', '--help')
VALUE_OPTIONS = {'--owner', '--actor', '--state', '--limit', '--offset', '--handoff-limit',
                 '--handoff-offset', '--file', '-f', '--items-offset', '--items-limit',
                 '--since', '--cursor', '--body-budget', '--ref-limit', '--ref-offset',
                 '--proposal-limit', '--proposal-offset', '--capability-limit', '--capability-offset',
                 '--recent', '--last', '--kind', '--role', '--silent-hours', '--silent-limit', '--silent-offset', '--days',
                 '--stale-offset', '--max-age',
                 '--until', '--reason', '--episode', '--request-id', '--lane', '--model'}


def help_requested(args):
    """True when args ask for help; side-effect free for every command."""
    for index, token in enumerate(args):
        if token in HELP_TOKENS and not (index and args[index - 1] in VALUE_OPTIONS):
            return True
    return False


_COMMAND_HELP_USAGE = {
    'find': 'find PHRASE [--kind KIND]... [--task TASK] [--state open|all] [--limit 1..20] '
            '[--author ACTOR|me] [--since DATE] [--until DATE] [--task-prefix PREFIX] '
            '[--item-kind KIND] [--cursor TOKEN] [--json]',
    'work': 'work [--mine | --owner ACTOR] [--state STATE] [--claimable] [--limit N | --whole] [--offset N] '
            '[--handoff-limit N] [--handoff-offset N] [--ref-limit N] [--ref-offset N] [--json]'
            ' | work lanes [--idle-minutes N] [--limit N] [--offset N] [--json]'
                ' | work summary TASK [TASK ...] [--json]',
    'owed': 'owed [--actor ME] [--limit N] [--json]',
    'review': 'review TASK [--rounds | --file payload.json]',
    'handoff': 'handoff TASK --file payload.json',
    'brief': 'brief TASK [--items-offset N] [--items-limit N] [--full] [--json]',
    'history': 'history TASK [--limit N | --recent N | --last N] [--since TIME] '
               '[--since-checkpoint | --since-my-checkpoint] [--kind comment|event] [--cursor TOKEN] '
               '[--body-budget BYTES]',
    'checkpoint': 'checkpoint TASK --file checkpoint.json [--json] | checkpoint TASK --provenance | '
                  'checkpoint TASK --verify | checkpoint TASK --latest [--provenance] | '
                  'checkpoint TASK --directions [--offset N] [--limit N]',
    'docs': 'docs [NAME] [--json] | docs --status [--json]',
    'waiting': 'waiting [--on-me | --all | --role ROLE] [--silent-hours N] [--limit N] [--offset N] [--silent-limit N] [--silent-offset N] [--stale-offset N] [--max-age N] [--json] | waiting --metrics [--days N] [--json] | waiting snooze TASK --until ISO8601 --reason TEXT [--episode ID] [--request-id ID] [--json]',
    'scores': 'scores [--days N|all] [--lane ACTOR] [--model MODEL] [--limit N] [--offset N] [--json] | scores assess TASK --file payload.json | scores void TASK --file payload.json',
    'standards': 'standards show [--version N] [--effective] [--json] | standards history [--json] | '
                 'standards lint [--json] | standards draft-propose --file FILE [--reason TEXT] [--json] | '
                 'standards draft-list [--status pending|accepted|rejected] [--json] | '
                 'standards waivers TASK [--json] | '
                 'standards sign-off TASK [--contribution ID] [--format text|json|markdown] [--out PATH] | '
                 'standards notifications [--json] | '
                 'standards inspect-commit --repo DIR --commit SHA [--target-ref REF]',
}


def contributor_command_help(command):
    """Static help for one known command, without configuration or server modules."""
    if command == 'files':
        return _files_parser().format_help()
    if command == 'wait':
        return _wait_parser(add_help=True).format_help()
    listed_usage, description = next(item for item in CONTRIBUTOR_COMMANDS
                                     if item[0].split()[0] == command)
    usage = _COMMAND_HELP_USAGE.get(command, listed_usage)
    return ('usage: %s\n\n%s\n%s\noptions:\n  -h, --help  show this help message and exit\n'
            % (usage, description, _COMMAND_HELP_MORE.get(command, '')))


# Further forms a command's help names after its description (kittrial-5bb.750 r3, OR-14).
_COMMAND_HELP_MORE = {
    'review': ('\nreview carry TASK --bundle ABSOLUTE-PATH --base COMMIT --summary TEXT [--lane LANE]\n'
               '             [--head COMMIT] [--repository URL] [--supersede-approved]\n'
               '  record a delivered Git bundle as a contribution (docs REVIEWS, structured contribution delivery)\n'),
}


# -- task files over SSH (kittrial-5bb.384, docs/TASK_FILES_DESIGN.md 3b option B) ------------------------
# One JSON header line, then exactly ``bytes`` raw bytes for a put; the answer is one JSON line, then the
# raw bytes of a get. The limits here are the endpoint's own (task_files.py); this file stays self-contained.
FILES_HEADER_LIMIT = 64 * 1024
FILES_STEP = 64 * 1024
SHA256_TEXT = re.compile(r'[0-9a-f]{64}')

WINDOWS_RESERVED = re.compile(r'(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?')

def _is_link(path):
    """A symbolic link, or on Windows a junction or any other reparse point."""
    if os.path.islink(path):
        return True
    try:
        return bool(getattr(os.lstat(path), 'st_file_attributes', 0) & 0x400)
    except OSError:
        return False

def _clean_file_name(name, for_disk=False):
    """The basename of ``name`` with nothing a path or a terminal obeys left in it; a refusal when none is left."""
    base = re.split(r'[\\/]', name)[-1].strip()
    base = TERMINAL_CONTROL.sub('', base)
    if not base or base in ('.', '..') or len(base) > 255 or ':' in base[:2]:
        raise ValueError('The file has no usable name; nothing was sent.')
    if for_disk and (WINDOWS_RESERVED.fullmatch(base) or base[-1] in '. '):
        raise ValueError('The file name %r cannot be written safely here (a reserved name, or it ends in a dot or space); '
                         'nothing was kept.' % base)
    return base

def _frame_exchange(config, header, body=None, sink=None):
    """Send one framed request; returns ``(answer dict, byte count received)``.

    ``body`` is ``(file object, length)`` sent after the header; ``sink(chunk)`` receives the bytes that follow
    the answer line. The whole exchange has TIMEOUT seconds of silence at most per step and an overall bound
    that grows with the bytes, so a stuck server cannot hold the client for ever.
    """
    argv, label = _argv(config)
    encoded = (json.dumps(header, ensure_ascii=False) + '\n').encode('utf-8')
    if len(encoded) > FILES_HEADER_LIMIT:
        raise ValueError('The request header is over its %d byte limit; nothing was sent.' % FILES_HEADER_LIMIT)
    import select, tempfile, threading
    size = body[1] if body else 0
    deadline = time.monotonic() + TIMEOUT + size / 16384.0 + (header.get('bytes') or 0) / 16384.0
    errors = tempfile.TemporaryFile()
    proc = subprocess.Popen(argv, shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    timer = threading.Timer(max(1.0, deadline - time.monotonic()), proc.kill)
    timer.daemon = True
    timer.start()
    received = 0
    try:
        try:
            proc.stdin.write(encoded)
            if body:
                sent = 0
                while sent < size:
                    chunk = body[0].read(min(FILES_STEP, size - sent))
                    if not chunk:
                        raise ValueError('The file got shorter while it was sent; the server stored nothing.')
                    proc.stdin.write(chunk)
                    sent += len(chunk)
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass  # the server answered without reading it all: its answer says why
        try:
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        first = proc.stdout.readline(FILES_HEADER_LIMIT * 4)
        if not first.endswith(b'\n'):
            proc.wait()
            errors.seek(0)
            tail = server_text(errors.read(1000).decode('utf-8', 'replace'))
            raise RuntimeError('%s failed (%s); outcome may be uncertain. %s' % (label, proc.returncode, tail))
        try:
            answer = json.loads(first.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            raise RuntimeError('Invalid endpoint response; inspect state before retrying.') from None
        if not isinstance(answer, dict) or not isinstance(answer.get('returncode'), int):
            raise RuntimeError('Invalid endpoint response; inspect state before retrying.')
        if sink is not None and answer['returncode'] == 0 and type(answer.get('frame_bytes')) is int:
            want = answer['frame_bytes']
            # The answer says how many bytes follow: the time to receive them is theirs, not the flat TIMEOUT.
            timer.cancel()
            timer = threading.Timer(TIMEOUT + want / 16384.0, proc.kill)
            timer.daemon = True
            timer.start()
            while received < want:
                chunk = proc.stdout.read(min(FILES_STEP, want - received))
                if not chunk:
                    break
                sink(chunk)
                received += len(chunk)
        return answer, received
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for handle in (proc.stdin, proc.stdout, errors):
            try:
                handle.close()
            except OSError:
                pass

def _files_refusal(answer):
    text = server_text((answer.get('stderr') or '').strip()) or 'The server refused the request.'
    sys.stderr.write(text + '\n')
    return 1

def _files_parser():
    parser = argparse.ArgumentParser(prog='files', add_help=True)
    sub = parser.add_subparsers(dest='verb', required=True)
    lister = sub.add_parser('list');lister.add_argument('task')
    getter = sub.add_parser('get');getter.add_argument('task');getter.add_argument('sha256')
    getter.add_argument('--out', required=True, help='an existing folder (not a link) to write the file in')
    getter.add_argument('--force', action='store_true', help='replace a regular file of the same name')
    putter = sub.add_parser('put');putter.add_argument('task');putter.add_argument('path')
    putter.add_argument('--direction', required=True, choices=('to-worker', 'from-worker'))
    putter.add_argument('--note');putter.add_argument('--media-type', dest='media_type')
    return parser


def _files_command(args, config, project, actor):
    a = _files_parser().parse_args(args)
    if not isinstance(actor, str) or not ACTOR.fullmatch(actor):
        raise ValueError('Supply a short contributor/session actor')
    header = {'action': 'file-' + a.verb, 'project': project, 'actor': actor, 'task': a.task}
    if a.verb == 'list':
        answer, _ = _frame_exchange(config, header)
        if answer['returncode'] != 0:return _files_refusal(answer)
        sys.stdout.write(answer['stdout']);sys.stdout.flush();sys.stderr.write(answer.get('stderr') or '')
        return 0
    if a.verb == 'put':
        status = os.stat(a.path)
        import stat as stat_module
        if not stat_module.S_ISREG(status.st_mode) or os.path.islink(a.path):
            raise ValueError('%s is not a regular file; nothing was sent.' % a.path)
        digest = hashlib.sha256()
        with open(a.path, 'rb') as source:
            size = 0
            for chunk in iter(lambda: source.read(FILES_STEP), b''):
                digest.update(chunk);size += len(chunk)
            header.update(name=_clean_file_name(os.path.basename(a.path)), direction=a.direction, bytes=size,
                          sha256=digest.hexdigest())
            if a.note is not None:header['note'] = a.note
            if a.media_type is not None:header['media_type'] = a.media_type
            source.seek(0)
            answer, _ = _frame_exchange(config, header, body=(source, size))
        if answer['returncode'] != 0:return _files_refusal(answer)
        sys.stdout.write(answer['stdout']);sys.stdout.flush();sys.stderr.write(answer.get('stderr') or '')
        return 0
    return _files_get(a, config, header)

def _files_get(a, config, header):
    if not SHA256_TEXT.fullmatch(a.sha256):
        raise ValueError('The file is named by its 64 hexadecimal sha256; nothing was asked for.')
    folder = a.out
    if _is_link(folder) or not os.path.isdir(folder):
        raise ValueError('--out must be an existing folder and not a link; nothing was asked for.')
    header['sha256'] = a.sha256
    temporary = os.path.join(folder, '.orchestra-get-%d-%s.part' % (os.getpid(), a.sha256[:12]))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    descriptor = os.open(temporary, flags, 0o600)
    digest = hashlib.sha256()
    kept = False
    try:
        with os.fdopen(descriptor, 'wb') as target:
            def sink(chunk):
                digest.update(chunk);target.write(chunk)
            answer, received = _frame_exchange(config, header, sink=sink)
        if answer['returncode'] != 0:return _files_refusal(answer)
        try:
            item = json.loads(answer['stdout'])
        except ValueError:
            raise RuntimeError('Invalid endpoint response; inspect state before retrying.') from None
        name = _clean_file_name(str(item.get('name', '')), for_disk=True)
        if (type(answer.get('frame_bytes')) is not int or received != answer['frame_bytes']
                or item.get('bytes') != received or digest.hexdigest() != a.sha256
                or item.get('sha256') != a.sha256):
            raise RuntimeError('The file did not arrive whole and as named (size or sha256 differs); nothing was kept.')
        final = os.path.join(folder, name)
        if _is_link(final):
            raise ValueError('%s is a link; it is never replaced. Nothing was kept.' % final)
        if a.force and os.path.lexists(final):
            import stat as stat_module
            if not stat_module.S_ISREG(os.lstat(final).st_mode):
                raise ValueError('%s is not a regular file; it is not replaced. Nothing was kept.' % final)
            os.replace(temporary, final)
        else:
            try:
                os.link(temporary, final)
            except FileExistsError:
                raise ValueError('%s exists; use --force to replace it. Nothing was kept.' % final) from None
            except OSError:
                if os.path.lexists(final):
                    raise ValueError('%s exists; use --force to replace it. Nothing was kept.' % final) from None
                os.rename(temporary, final)
        kept = True
        sys.stdout.write(json.dumps({'path': final, 'sha256': a.sha256, 'bytes': received}, ensure_ascii=False) + '\n')
        sys.stderr.write(answer.get('stderr') or '')
        return 0
    finally:
        if not kept or os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass

def _standards_inspect_commit(args, out_path=None):
    parser = argparse.ArgumentParser(prog='standards inspect-commit', add_help=True)
    parser.add_argument('--repo', default='.')
    parser.add_argument('--commit', required=True)
    parser.add_argument('--target-ref', dest='target_ref', default='refs/heads/main')
    parser.add_argument('--out', dest='sub_out')
    parsed = parser.parse_args(args)
    commit = parsed.commit.strip().lower()
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit):
        raise ValueError('commit must be a 40- or 64-character hex SHA')
    repo = parsed.repo

    def git_cmd(*gargs):
        done = subprocess.run(
            ['git', '--no-optional-locks', '-c', 'protocol.allow=never', '-C', repo, *gargs],
            capture_output=True, timeout=60, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        if done.returncode:
            err = (done.stderr or b'').decode('utf-8', 'replace').strip()
            raise ValueError('git %s failed: %s' % (' '.join(gargs[:2]), err or done.returncode))
        return done.stdout

    resolved = git_cmd('rev-parse', '--verify', commit + '^{commit}').decode('ascii', 'replace').strip().lower()
    target_sha = git_cmd('rev-parse', '--verify', parsed.target_ref + '^{commit}').decode('ascii', 'replace').strip().lower()
    merge_base = git_cmd('merge-base', target_sha, resolved).decode('ascii', 'replace').strip().lower()
    raw_diff = git_cmd('diff', '--name-only', '-z', '--no-renames', merge_base, resolved)
    changed = sorted({p.decode('utf-8', 'replace') for p in raw_diff.split(b'\0') if p})
    tree_files = {}
    for rel in changed:
        listing = git_cmd('ls-tree', '-z', '--full-tree', resolved, '--', rel)
        for entry in listing.split(b'\0'):
            meta, _, name = entry.partition(b'\t')
            parts = meta.split()
            if entry and name.decode('utf-8', 'replace') == rel and len(parts) == 3:
                mode, kind, obj = (x.decode('ascii', 'replace') for x in parts)
                if kind == 'blob' and mode in ('100644', '100755'):
                    blob = git_cmd('cat-file', 'blob', obj)
                    is_text = len(blob) <= 10_485_760 and b'\x00' not in blob[:8192]
                    lines = (0 if not blob else blob.count(b'\n') + (0 if blob.endswith(b'\n') else 1)) if is_text else None
                    tree_files[rel] = {'regular_text': is_text, 'line_count': lines}
                else:
                    tree_files[rel] = {'regular_text': False, 'line_count': None}
    payload = {
        'schema_version': 1,
        'commit': resolved,
        'target_ref': parsed.target_ref,
        'merge_base': merge_base,
        'changed_files': changed,
        'tree_files': tree_files,
        'ci_checks': [],
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False) + '\n'
    dest = parsed.sub_out or out_path
    if dest:
        with open(dest, 'w', encoding='utf-8', newline='') as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    return 0


# The client ships standalone. Match the host observer’s bounds and bundle signature.
BUNDLE_MAX_BYTES = 2 * 1024 ** 3
BUNDLE_BLOCK_BYTES = 1024 * 1024
BUNDLE_GIT_TIMEOUT = 60
BUNDLE_SIGNATURE = re.compile(rb'# v[23] git bundle')
CARRY_COMMIT = re.compile(r'(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})')
CARRY_REFS_SHOWN = 10


# Copy of record_json.nesting, check and loads (kittrial-5bb.108); client.py ships standalone.
# The review read and the write receipt can carry record and comment text other people wrote.
JSON_NESTING_MAX = 64
JSON_NESTING_MESSAGE = 'JSON nested too deeply (more than %d levels)' % JSON_NESTING_MAX
_JSON_NESTING_TOKEN = re.compile(r'\\.|["\[\]{}]', re.DOTALL)


def guarded_json_loads(text):
    """Parse text somebody else wrote: bounded nesting, and never a RecursionError."""
    scan = text.decode('utf-8', 'replace') if isinstance(text, (bytes, bytearray)) else text
    if isinstance(scan, str) and scan.count('[') + scan.count('{') > JSON_NESTING_MAX:
        depth = 0
        in_string = False
        for match in _JSON_NESTING_TOKEN.finditer(scan):
            token = match.group()
            if token == '"':
                in_string = not in_string
            elif in_string or token[0] == '\\':
                continue
            elif token in '[{':
                depth += 1
                if depth > JSON_NESTING_MAX:
                    raise ValueError(JSON_NESTING_MESSAGE)
            elif depth:
                depth -= 1
    try:
        return json.loads(text)
    except RecursionError:
        raise ValueError(JSON_NESTING_MESSAGE) from None


def bundle_heads(raw):
    heads = []
    for line in str(raw or '').splitlines():
        parts = line.split()
        if len(parts) >= 2 and CARRY_COMMIT.fullmatch(parts[0]):
            heads.append({'commit': parts[0].lower(), 'ref': parts[1]})
    return heads


def _private_bundle_git(args):
    directory = Path(args[-1]).parent
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL='',
               GIT_NO_LAZY_FETCH='1', GIT_PROTOCOL_FROM_USER='0', GIT_TERMINAL_PROMPT='0',
               GIT_CEILING_DIRECTORIES=str(directory.parent))
    argv = ['git', '--no-optional-locks', '--literal-pathspecs', '-c', 'core.fsmonitor=false',
            '-c', 'core.hooksPath=' + os.devnull, '-c', 'protocol.allow=never', '-c', 'diff.external=',
            *args]
    try:
        result = subprocess.run(argv, cwd=directory, env=env, capture_output=True, timeout=BUNDLE_GIT_TIMEOUT,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        raise ValueError('git bundle list-heads timed out') from None
    if result.returncode:
        raise ValueError(result.stderr[:500].decode('utf-8', 'replace').strip() or 'git bundle list-heads failed')
    return result.stdout.decode('utf-8', 'replace')


def observe_bundle_private(path, git=None):
    """Hash, count and list the same private copy, including for a concurrently replaced source."""
    import stat
    import tempfile
    if os.path.islink(path):
        raise ValueError('Delivered bundle must not be a symlink')
    flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
             | getattr(os, 'O_BINARY', 0))
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError('Delivered bundle is not a readable file: %s' % path) from exc
    # fstat precedes fdopen: even a directory that a buffered reader would refuse
    # immediately has exactly one fd owner throughout.
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Delivered bundle is not a regular file: %s' % path)
        limit_error = 'Delivered bundle exceeds the %d-byte observation limit' % BUNDLE_MAX_BYTES
        if info.st_size > BUNDLE_MAX_BYTES:
            raise ValueError(limit_error)
        with os.fdopen(fd, 'rb', closefd=False) as source, tempfile.TemporaryDirectory() as directory:
            first = source.readline(200)
            if not BUNDLE_SIGNATURE.match(first):
                raise ValueError('Delivered file has no git bundle signature')
            copy = Path(directory).absolute() / 'delivery.bundle'
            digest = hashlib.sha256()
            size = 0
            with copy.open('xb') as target:
                block = first
                while block:
                    size += len(block)
                    if size > BUNDLE_MAX_BYTES:
                        raise ValueError(limit_error)
                    target.write(block)
                    digest.update(block)
                    block = source.read(min(BUNDLE_BLOCK_BYTES, BUNDLE_MAX_BYTES - size + 1))
                target.flush()
                os.fsync(target.fileno())
                if os.fstat(target.fileno()).st_size != size:
                    raise ValueError('Private bundle size differs from the byte count copied')
            runner = _private_bundle_git if git is None else git
            raw = runner(['bundle', 'list-heads', '--', str(copy)])
            return dict(path=os.fspath(path), bytes=size, sha256=digest.hexdigest(),
                        heads=bundle_heads(raw), heads_error=None)
    finally:
        os.close(fd)


class CarrySignal(BaseException):
    """SIGTERM or SIGHUP during the bundle observation (kittrial-5bb.750 r3, OR-6).

    A BaseException, so the private directory's ``with`` and subprocess.run's kill-on-exception
    both run, as they do for KeyboardInterrupt."""

    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _observe_with_signals(path):
    """observe_bundle_private, with SIGTERM and SIGHUP raised as CarrySignal while it runs.

    Only a signal left at its default action is mapped: one the caller ignores (nohup) stays ignored.
    Each handler is restored afterwards.

    subprocess.run kills its child on an exception only once it is inside ``communicate``. A signal
    that arrives earlier in it (while Popen starts git) is held back and raised as ``communicate``
    is entered, so git never outlives carry; one still held back at the end is raised then
    (kittrial-7tht, R3-02). The interpreter's profile hook reports that entry, with no timer or
    thread, and is set only while a signal is held back."""
    import signal
    import threading
    installed = {}
    held = []
    profile = sys.getprofile()
    def in_subprocess(frame, name):
        return frame.f_code.co_name == name and frame.f_globals is vars(subprocess)
    def owned(frame, event, arg):
        if event == 'call' and in_subprocess(frame, 'communicate'):
            raise CarrySignal(held[0])
    def interrupt(signum, frame):
        while frame is not None and not in_subprocess(frame, 'communicate'):
            if in_subprocess(frame, 'run'):
                held.append(signum)
                sys.setprofile(owned)
                return
            frame = frame.f_back
        raise CarrySignal(signum)
    try:
        if threading.current_thread() is threading.main_thread():
            for name in ('SIGTERM', 'SIGHUP'):
                signum = getattr(signal, name, None)
                if signum is not None and signal.getsignal(signum) == signal.SIG_DFL:
                    installed[signum] = signal.signal(signum, interrupt)
        return observe_bundle_private(path)
    finally:
        if held:
            sys.setprofile(profile)
        for signum, previous in installed.items():
            signal.signal(signum, previous)
        if held:
            raise CarrySignal(held[0])


def _carry_commit(value):
    if not CARRY_COMMIT.fullmatch(value):
        raise argparse.ArgumentTypeError('expected a full 40- or 64-character hexadecimal commit')
    return value.lower()


def _carry_head(observation, explicit):
    if observation['heads_error']:
        raise ValueError(observation['heads_error'])
    heads = observation['heads']
    candidates = {head['commit'] for head in heads
                  if head['ref'] == 'HEAD' or head['ref'].startswith('refs/heads/')}
    if not candidates:
        refs = _carry_listed([head['ref'] for head in heads]) or '(none)'
        raise ValueError('Bundle advertises no branch head or HEAD. Advertised refs: ' + refs)
    if explicit is not None:
        if explicit not in candidates:
            raise ValueError('The requested head %s is not an advertised branch head or HEAD' % explicit)
        return explicit
    if len(candidates) != 1:
        raise ValueError('Supply --head to choose among ' + _carry_listed(sorted(candidates)))
    return next(iter(candidates))


def _carry_listed(names):
    """The first CARRY_REFS_SHOWN names and the count: a crafted bundle may advertise any number of refs."""
    text = ', '.join(name[:200] for name in names[:CARRY_REFS_SHOWN])
    if len(names) > CARRY_REFS_SHOWN:
        text += ' and %d more (%d in all)' % (len(names) - CARRY_REFS_SHOWN, len(names))
    return text


def _carry_record(options, observation, head, state):
    import uuid
    required = {'contribution', 'latest_comment_id', 'review_state', 'workflow_state'}
    if not isinstance(state, dict) or not required.issubset(state):
        raise ValueError('Incomplete review response. Read review %s again before carrying.' % options.task)
    prior = state['contribution']
    relation = {'supersedes': None}
    if prior is not None:
        if not isinstance(prior, dict) or not prior.get('comment_id'):
            raise ValueError('Review response is missing the current contribution id')
        if state['review_state'] == 'integrated':
            relation['follows'] = prior['comment_id']
        else:
            if (state['workflow_state'] in ('awaiting-integration', 'held') and state.get('approval_move')
                    and not options.supersede_approved):
                raise ValueError('A new revision would reset the standing approval. Use --supersede-approved to proceed.')
            relation['supersedes'] = prior['comment_id']
    repository = options.repository if options.repository is not None else (prior or {}).get('repository')
    if not repository:
        raise ValueError('supply --repository; this task has no earlier contribution to take it from')
    payload = dict(schema_version=1, task=options.task, operation='contribute', operation_id=str(uuid.uuid4()),
                   previous=state['latest_comment_id'], repository=repository, summary=options.summary,
                   commit=head, base_commit=options.base,
                   delivery=dict(kind='bundle', path=options.bundle, sha256=observation['sha256']), **relation)
    if options.lane is not None:
        payload['carried_for'] = {'lane': options.lane}
    return payload


def _carry_post(config, wire, task):
    advice = 'Read review %s again and decide the relation afresh.' % task
    for attempt in range(2):
        try:
            response = _send(config, wire)
            if not isinstance(response, dict) or type(response.get('returncode')) is not int:
                raise UncertainResponse('Invalid endpoint response after the review write')
            if response['returncode'] == 124:
                raise UncertainResponse(response.get('stderr') or 'Review write outcome is uncertain')
            if response['returncode']:
                message = response.get('stderr') or 'Review write refused'
                # endpoint.py serializes the exception and its canonical detail line.
                if message.startswith('StaleReviewPrevious:'):
                    message = message.rstrip() + '\n' + advice
                raise ValueError(message)
            try:
                receipt = guarded_json_loads(response['stdout'])
            except (KeyError, ValueError, TypeError):
                receipt = None
            if not isinstance(receipt, dict) or not isinstance(receipt.get('comment_id'), str) or not receipt['comment_id']:
                raise UncertainResponse('Review write returned no comment id. Inspect review %s.' % task)
            return receipt
        except UncertainResponse:
            if attempt:
                raise


#: kittrial-5bb.750: the sentence when a read carries no usable merge-gate answer. Fail closed:
#: an older server, the in-process backend and anything not an object never approve.
PREMERGE_NO_BLOCK = 'the server does not expose its merge-gate answer, so premerge cannot approve'


def _local_config(path):
    """The client's local configuration document (review carry and premerge read it alike)."""
    return json.loads(Path(path).read_text())


#: The refusal codes a merge_gate block may carry (merge_gate.MARKED_CODES and the read block's
#: ``not-independent``). r2 (C-R750S2-07): any other code is not echoed.
PREMERGE_REFUSAL_CODES = ('held', 'chain-unreadable', 'task-row', 'task-closed', 'head-required', 'not-approved',
                          'not-independent')
#: The longest refusal sentence premerge shows, and the longest line of a failed read's stderr.
PREMERGE_SENTENCE_MAX = 600
PREMERGE_STDERR_MAX = 200
PREMERGE_HEAD = re.compile(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})')
#: r3 (C-R750S2-20): the only approved_head that can approve, as merge_gate.CANONICAL_HEAD:
#: lower-case, 40 or 64 hex, compared as the server sent it. PREMERGE_HEAD only decides
#: whether a value is safe to print.
PREMERGE_CANONICAL_HEAD = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
PREMERGE_UNKNOWN_REFUSAL = 'the server refused with an answer premerge does not recognise, so premerge cannot approve'
PREMERGE_READ_FAILED = 'the review read failed, so premerge cannot approve'


def _one_line(text, limit):
    """The first line of ``text``, cut to ``limit`` characters and escaped for a terminal."""
    first = text.split('\n', 1)[0].split('\r', 1)[0]
    if len(first) > limit:
        first = first[:limit] + '...'
    return server_text(first)


def premerge_refusal(block):
    """``(code, sentence)`` of a block's refusal, only as documented (r2, C-R750S2-07).

    ``code`` is one of :data:`PREMERGE_REFUSAL_CODES`, or ``None`` when the refusal is not a
    recognised object; ``sentence`` is the server's sentence for a recognised code when it is
    a string (one line, cut, escaped), else ``None``. Nothing else of the refusal is used.
    """
    refusal = block.get('refusal') if isinstance(block, dict) else None
    if not isinstance(refusal, dict):
        return None, None
    code = refusal.get('code')
    if not isinstance(code, str) or code not in PREMERGE_REFUSAL_CODES:
        return None, None
    sentence = refusal.get('sentence')
    return code, (_one_line(sentence, PREMERGE_SENTENCE_MAX) if isinstance(sentence, str) else None)


def premerge_decision(block, head):
    """``(exit_code, message)`` for one ``merge_gate`` block and a validated head (kittrial-5bb.750).

    Fail closed: a block that is absent, null or not an object, a block WITHOUT a ``refusal``
    member (r2, C-R750S2-02: only an explicit null clears), a refusal that is not null, or an
    ``approved_head`` that is not canonical (lower-case 40 or 64 hex, r3) and exactly
    ``head.lower()`` never approves (exit 3). The same
    rule holds for any HTTP consumer of the brief's ``review.merge_gate``. The message holds
    only documented fields (r2, C-R750S2-07): a known code and its sentence, and an
    ``approved_head`` only when it is 40 or 64 hex digits.
    """
    if not isinstance(block, dict) or 'refusal' not in block:
        return 3, PREMERGE_NO_BLOCK
    if block['refusal'] is not None:
        code, sentence = premerge_refusal(block)
        if code is None:
            return 3, PREMERGE_UNKNOWN_REFUSAL
        return 3, '%s (%s)' % (sentence if sentence is not None else 'refused', code)
    approved = block.get('approved_head')
    if isinstance(approved, str) and PREMERGE_CANONICAL_HEAD.fullmatch(approved) and approved == head.lower():
        return 0, 'head %s is the approved head of this task' % head.lower()
    shown = approved if isinstance(approved, str) and PREMERGE_HEAD.fullmatch(approved) else 'none'
    return 3, ('head %s is not the approved head of this task (approved: %s), so premerge cannot approve'
               % (head.lower(), shown))


#: kittrial-5bb.750 slice 3 (PLAN-k750-r11 §3.4): the bounds of each git call premerge makes.
PREMERGE_GIT_TIMEOUT = 60
PREMERGE_DIFF_MAX = 4 * 1024 * 1024
PREMERGE_ANSWER_MAX = 4096
#: The file names a warning shows, and the longest name, ref or reason shown, in characters.
PREMERGE_NAMES_SHOWN = 10
PREMERGE_TEXT_MAX = 200
PREMERGE_OBJECT_ID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')


class PremergeUncheckable(Exception):
    """A comparison that could not be made: ``stage`` names where it stopped, ``reason`` says why."""

    def __init__(self, stage, reason):
        super().__init__('%s: %s' % (stage, reason))
        self.stage = stage
        self.reason = reason


def _premerge_shown(text, limit=PREMERGE_TEXT_MAX):
    """``text`` as ONE printable line of at most ``limit`` characters (before the escapes); None: uncut."""
    if limit is not None and len(text) > limit:
        text = text[:limit - 3] + '...'
    text = text.encode('utf-8', 'replace').decode('utf-8')
    return server_text(text).replace('\n', '\\n').replace('\t', '\\t')


def _premerge_git_env():
    """The caller's environment without any ``GIT_*`` variable, plus the offline controls of
    interface_schema_source._git, GIT_OPTIONAL_LOCKS, and no grafts (--no-replace-objects leaves those on)."""
    env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL='',
               GIT_PROTOCOL_FROM_USER='0', GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0',
               GIT_GRAFT_FILE=os.devnull)
    return env


def _premerge_git(repo, args, limit, step):
    """``(returncode, stdout, stderr)`` of one read-only, offline git call in ``repo``.

    No shell; at most PREMERGE_GIT_TIMEOUT seconds; at most ``limit`` bytes of stdout, and git is
    killed as soon as it prints more. stderr is read to its end but only its start is kept.
    """
    import threading
    command = ['git', '--no-pager', '--no-replace-objects', '--no-optional-locks', '--literal-pathspecs',
               '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull, '-c', 'protocol.allow=never',
               '-c', 'diff.external=', '-c', 'gc.auto=0', '-C', repo, *args]
    posix = os.name == 'posix'
    deadline = time.monotonic() + PREMERGE_GIT_TIMEOUT
    try:
        # Its own session on POSIX, so that a kill also reaches a child git may have started.
        process = subprocess.Popen(command, env=_premerge_git_env(), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=posix,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except OSError as exc:
        raise PremergeUncheckable('git-missing', 'git could not be started for %s: %s'
                                  % (step, exc.strerror or type(exc).__name__)) from None
    kept = {}

    def read(name, stream, bound):
        try:
            kept[name] = stream.read(bound)
            while name == 'stderr' and stream.read(65536):
                pass
        except (OSError, ValueError):
            pass
    readers = [threading.Thread(target=read, args=each, daemon=True)
               for each in (('stdout', process.stdout, limit + 1), ('stderr', process.stderr, PREMERGE_ANSWER_MAX))]
    ended = False
    try:
        for reader in readers:
            reader.start()
        readers[0].join(max(0, deadline - time.monotonic()))
        if len(kept.get('stdout', b'')) > limit:
            raise PremergeUncheckable('output-bound', '%s printed more than %d bytes' % (step, limit))
        try:
            if readers[0].is_alive():
                raise subprocess.TimeoutExpired(command, PREMERGE_GIT_TIMEOUT)
            returncode = process.wait(timeout=max(0.01, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise PremergeUncheckable('timeout', '%s did not finish in %s seconds'
                                      % (step, PREMERGE_GIT_TIMEOUT)) from None
        ended = True
        if 'stdout' not in kept:
            raise PremergeUncheckable('malformed-output', 'the output of %s could not be read' % step)
        readers[1].join(1)
        return returncode, kept['stdout'], kept.get('stderr', b'')
    finally:
        if not ended:
            try:
                # Not reaped yet, so the id still names this process (and its group).
                if posix:
                    import signal
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except OSError:
                pass
            process.wait()
        for reader, stream in zip(readers, (process.stdout, process.stderr)):
            if reader.ident is not None:
                reader.join(1)
            if not reader.is_alive():
                stream.close()


def _premerge_failed(step, returncode, stderr):
    """The reason for a git call that failed: its exit status, and git's own line about it.

    git may print hints first (one about grafts, whenever a graft file is named), so those are passed over.
    """
    lines = [each for each in stderr.decode('utf-8', 'replace').splitlines()
             if each.strip() and not each.startswith('hint:')]
    said = next((each for each in lines if each.startswith(('fatal:', 'error:'))), lines[0] if lines else '')
    return '%s exited %d%s' % (step, returncode, ': ' + said.strip() if said else '')


def _premerge_object_id(output, step):
    """The one full object id that is the whole output, or the answer is malformed."""
    text = output.decode('ascii', 'replace')
    if not text.endswith('\n') or not PREMERGE_OBJECT_ID.fullmatch(text[:-1]):
        raise PremergeUncheckable('malformed-output', '%s did not print exactly one full object id' % step)
    return text[:-1]


def _premerge_precheck(repo):
    """Refuse a partial or promisor clone, then anything but the top of a checkout (or a bare repository)."""
    step = 'the partial-clone check'
    returncode, output, stderr = _premerge_git(
        repo, ['config', '--local', '--includes', '--get-regexp',
               r'^(extensions\.partialclone|remote\..*\.promisor)$'], PREMERGE_ANSWER_MAX, step)
    if output:
        raise PremergeUncheckable('partial-clone', 'this checkout fetches missing objects on demand, and premerge '
                                                   'runs offline')
    if returncode != 1:
        raise PremergeUncheckable('partial-clone', 'not a repository, or one owned by another account: '
                                  + _premerge_failed(step, returncode, stderr))
    # git reads a literal path relative to --repo, so below the top tests/ would silently match nothing.
    step = 'the top-level check'
    returncode, output, stderr = _premerge_git(repo, ['rev-parse', '--show-prefix'], PREMERGE_ANSWER_MAX, step)
    if returncode:
        raise PremergeUncheckable('top-level', _premerge_failed(step, returncode, stderr))
    if output != b'\n':
        raise PremergeUncheckable('top-level', '--repo is not the top of its checkout but its folder %s; give the top'
                                  % (output.decode('utf-8', 'replace').rstrip('\n') or '(unknown)'))


def _premerge_resolve(repo, ref, name):
    """The full commit id ``ref`` names now. ``name`` is head, main or release."""
    step = 'rev-parse of the ' + name
    returncode, output, stderr = _premerge_git(
        repo, ['rev-parse', '--verify', '--end-of-options', ref + '^{commit}'], PREMERGE_ANSWER_MAX, step)
    if returncode:
        raise PremergeUncheckable('resolve-' + name, _premerge_failed(step, returncode, stderr))
    found = _premerge_object_id(output, step)
    if name == 'head' and found != ref:
        # A branch may bear a name that looks like the id, and a longer hash abbreviates to a shorter one.
        raise PremergeUncheckable('resolve-head', 'the head names another commit in this checkout, ' + found)
    return found


def _premerge_compare(repo, main_id, tip_id, paths):
    """``(base, names)``: the merge base of two resolved ids, and what main changed under ``paths`` since it.

    A path goes to git without its trailing slash, so that ``tests/`` also covers a ``tests`` that is a
    symbolic link or a submodule; no ignore setting of the repository may hide a submodule's change.
    """
    returncode, output, stderr = _premerge_git(repo, ['merge-base', main_id, tip_id], PREMERGE_ANSWER_MAX,
                                               'merge-base')
    if returncode == 1:
        raise PremergeUncheckable('merge-base', 'no common ancestor' + (
            ': ' + _premerge_failed('merge-base', returncode, stderr) if stderr.strip() else ''))
    if returncode:
        raise PremergeUncheckable('merge-base', _premerge_failed('merge-base', returncode, stderr))
    base = _premerge_object_id(output, 'merge-base')
    returncode, output, stderr = _premerge_git(
        repo, ['diff', '--name-only', '-z', '--no-renames', '--no-ext-diff', '--ignore-submodules=none', base, main_id, '--',
               *[path.rstrip('/') or path for path in paths]], PREMERGE_DIFF_MAX, 'diff')
    if returncode:
        raise PremergeUncheckable('diff', _premerge_failed('diff', returncode, stderr))
    if not output:
        return base, []
    names = output.split(b'\0')
    if names.pop() or not names or not all(names):
        raise PremergeUncheckable('malformed-output', 'diff did not print a list of names that each end with NUL')
    return base, [name.decode('utf-8', 'replace') for name in names]


def premerge_tests_check(repo, head, main_ref, release, paths):
    """Check 3 (PLAN-k750-r11 §3.4): is the merge base, or the release's, behind main on ``paths``?

    Read-only and offline, in the caller's checkout ``repo``. Every ref is resolved once, and only
    object ids reach merge-base and diff. Returns ``{main, release, warnings, checked}``. It never
    raises for something git did or did not do: a comparison that could not be made is a warning
    with its stage, never silence.
    """
    shown_paths = ', '.join(_premerge_shown(path) for path in paths)
    result = {'main': None, 'release': None, 'warnings': [],
              'checked': {'head': False, 'release': None if release is None else False}}

    def attempt(work):
        """``(value, None)``, or ``(None, the PremergeUncheckable)``: no failure to run git may block a merge."""
        try:
            return work(), None
        except PremergeUncheckable as exc:
            return None, exc
        except Exception as exc:
            return None, PremergeUncheckable('git-run', '%s: %s' % (type(exc).__name__, exc))

    _, blocked = attempt(lambda: _premerge_precheck(repo))
    if blocked is None:
        result['main'], blocked = attempt(lambda: _premerge_resolve(repo, main_ref, 'main'))
    for comparison, ref in (('head', head), ('release', release)):
        if ref is None:
            continue
        found, failed = None, blocked
        if failed is None:
            tip, failed = attempt(lambda: _premerge_resolve(repo, ref, comparison))
            if failed is None:
                if comparison == 'release':
                    result['release'] = tip
                found, failed = attempt(lambda: _premerge_compare(repo, result['main'], tip, paths))
        if failed is not None:
            result['warnings'].append({'comparison': comparison, 'stage': failed.stage, 'text': (
                'WARNING: could not check %s against main%s: %s: %s' % (
                    shown_paths, ' for release ' + _premerge_shown(ref) if comparison == 'release' else '',
                    failed.stage, _premerge_shown(failed.reason)))})
            continue
        result['checked'][comparison] = True
        base, names = found
        if names:
            result['warnings'].append({'comparison': comparison, 'stage': 'behind', 'text': (
                'WARNING: the merge base %s%s is behind %s (%s) on %s: %d file(s) changed on main since (first %d: '
                '%s). Rebase or merge main and rerun the tests before merging.' % (
                    base[:12], ' of release ' + _premerge_shown(ref) if comparison == 'release' else '',
                    _premerge_shown(main_ref), result['main'][:12], shown_paths, len(names), PREMERGE_NAMES_SHOWN,
                    ', '.join(_premerge_shown(name) for name in names[:PREMERGE_NAMES_SHOWN])))})
    return result


def premerge(args, cli):
    """``premerge TASK --head COMMIT [--repo .] [--main-ref REF] [--release REF] [--tests-path P]... [--json]``.

    The approval step (kittrial-5bb.750, slice 2): it reads ``review TASK`` through the endpoint
    and uses only its ``merge_gate`` block. Every refusal exits 3 before any git runs.
    Then, only for an approved head, the ``tests/`` comparison (slice 3, premerge_tests_check):
    it can only warn, so the exit stays 0.
    r2: a success envelope without a string stdout is the documented refusal (RC item 12),
    and a failed read shows only the first line of its stderr, cut and escaped (C-R750S2-07).
    """
    parser = argparse.ArgumentParser(prog='premerge', allow_abbrev=False)
    parser.add_argument('task')
    parser.add_argument('--head', required=True)
    parser.add_argument('--repo', default='.', help='the top of the checkout to compare in (never written)')
    parser.add_argument('--main-ref', default='refs/heads/main')
    parser.add_argument('--release', help='also compare the merge base of this release ref')
    parser.add_argument('--tests-path', action='append', help='a literal path to compare; repeatable (tests/)')
    parser.add_argument('--json', action='store_true')
    options = parser.parse_args(args)
    if not CARRY_COMMIT.fullmatch(options.head):
        parser.error('Invalid head: give the full commit id being merged (40 or 64 hex digits, nothing else)')
    # Slice 3, §3.4 step 1: refused before the read and before any git. The value is not echoed.
    if '\0' in options.repo:
        parser.error('Invalid --repo: it contains a NUL')
    for field, value in (('--main-ref', options.main_ref), ('--release', options.release)):
        if value is not None and (value.startswith('-') or '\0' in value or '\n' in value):
            parser.error('Invalid %s: a ref may not start with - or contain a NUL or a newline' % field)
    if any('\0' in path or '\n' in path for path in options.tests_path or ()):
        parser.error('Invalid --tests-path: a path may not contain a NUL or a newline')
    if not cli.config or not cli.project:
        parser.error('--config and --project are required')
    document = None

    def read_failed(said):
        # r3 (C-R750S2-22): the stderr line as before; with --json, also the documented object
        # on stdout (approved false, the fixed sentence), so automation always gets an answer.
        print(said, file=sys.stderr)
        if options.json:
            emit(json.dumps({'task': options.task, 'head': options.head.lower(), 'approved': False,
                             'message': PREMERGE_READ_FAILED}, sort_keys=True) + '\n', sys.stdout, 3)
        return 3

    def emit(output, stream, code):
        # r3a (C-R750S2-30): --out FILE is written ONLY on exit 0. On a nonzero exit (a failed
        # read or a refusal) FILE is neither created nor truncated (CLI contract, --out), and the
        # --json answer goes to stdout instead.
        # ANSWER-k750s34 point 2: the approval is already recorded, so when FILE cannot be written the
        # whole answer goes to stdout first; then one line, and the exit `wait --out` gives for the same.
        if cli.out and stream is sys.stdout and code == 0:
            try:
                Path(cli.out).write_text(output, encoding='utf-8', newline='\n')
            except OSError as exc:
                sys.stdout.write(output)
                sys.stdout.flush()
                print('could not write --out %s: %s: %s' % (
                    _premerge_shown(str(cli.out), None), type(exc).__name__,
                    _premerge_shown(exc.strerror or str(exc))), file=sys.stderr)
                return 2
        else:
            stream.write(output)
        return code
    try:
        config = _local_config(cli.config)
        read = request(config, cli.project, cli.actor, [options.task], 'review')
    except (ValueError, RuntimeError, OSError) as exc:
        # kittrial-dt23 (C-R750S2-31): the fixed sentence first, as for a nonzero read status.
        shown = _one_line(str(exc), PREMERGE_STDERR_MAX)
        return read_failed(PREMERGE_READ_FAILED + (': ' + shown if shown else ''))
    if not isinstance(read, dict) or type(read.get('returncode')) is not int:
        return read_failed(PREMERGE_READ_FAILED)
    if read['returncode']:
        said = read.get('stderr')
        shown = _one_line(said, PREMERGE_STDERR_MAX) if isinstance(said, str) and said.strip() else ''
        return read_failed(PREMERGE_READ_FAILED + (': ' + shown if shown else ''))
    stdout = read.get('stdout')
    if isinstance(stdout, str):
        try:
            document = guarded_json_loads(stdout)
        except (ValueError, RecursionError):
            document = None
    block = document.get('merge_gate') if isinstance(document, dict) else None
    code, message = premerge_decision(block, options.head)
    compared = premerge_tests_check(options.repo, options.head.lower(), options.main_ref, options.release,
                                    options.tests_path or ['tests/']) if code == 0 else None
    if options.json:
        answer = {'task': options.task, 'head': options.head.lower(), 'approved': code == 0, 'message': message}
        refusal_code, sentence = premerge_refusal(block)
        if refusal_code is not None:
            answer['refusal'] = dict({'code': refusal_code}, **({'sentence': sentence} if sentence is not None else {}))
        if compared is not None:
            answer.update(compared)
        output = json.dumps(answer, sort_keys=True) + '\n'
    else:
        output = server_text(message) + '\n'
        if compared is not None:
            # Always the full id, so that a stale local main shows.
            output += 'main is %s at %s\n' % (
                _premerge_shown(options.main_ref), compared['main'] or '(not resolved)')
            output += ''.join(each['text'] + '\n' for each in compared['warnings'])
    # --json answers on stdout either way; the plain text of a refusal goes to stderr.
    stream = sys.stdout if code == 0 or options.json else sys.stderr
    return emit(output, stream, code)


def review_carry(args, cli):
    parser = argparse.ArgumentParser(prog='review carry', allow_abbrev=False)
    parser.add_argument('task')
    parser.add_argument('--bundle', required=True)
    parser.add_argument('--base', required=True, type=_carry_commit)
    parser.add_argument('--summary', required=True)
    parser.add_argument('--lane')
    parser.add_argument('--head', type=_carry_commit)
    parser.add_argument('--repository')
    parser.add_argument('--supersede-approved', action='store_true')
    options = parser.parse_args(args)
    if not cli.config or not cli.project:
        parser.error('--config and --project are required')
    if not isinstance(cli.actor, str) or not ACTOR.fullmatch(cli.actor):
        # The rule _wire applies, checked before a copy of up to BUNDLE_MAX_BYTES is made (OR-13).
        print('Supply a short contributor/session actor', file=sys.stderr)
        return 1
    try:
        config = _local_config(cli.config)
        observation = _observe_with_signals(options.bundle)
        head = _carry_head(observation, options.head)
        read = request(config, cli.project, cli.actor, [options.task], 'review')
        if not isinstance(read, dict) or type(read.get('returncode')) is not int:
            raise ValueError('Invalid review read response')
        if read['returncode']:
            raise ValueError(read['stderr'] or 'Review read failed')
        payload = _carry_record(options, observation, head, guarded_json_loads(read['stdout']))
        wire = _wire(cli.project, cli.actor, [options.task], 'review', None, review_payload=payload)
        receipt = _carry_post(config, wire, options.task)
    except CarrySignal as exc:
        print('review carry stopped by signal %d; its private bundle copy was removed' % exc.signum, file=sys.stderr)
        return 128 + exc.signum
    except (ValueError, RuntimeError, OSError) as exc:
        print(server_text(str(exc)), file=sys.stderr)
        return 1
    # The receipt's warnings, such as open review items, on stderr; stdout stays `id head` (QB).
    warnings = receipt.get('warnings')
    for warning in warnings if isinstance(warnings, list) else ():
        if isinstance(warning, str):
            print(server_text('warning: ' + warning), file=sys.stderr)
    output = '%s %s\n' % (server_text(receipt['comment_id']), head)
    if cli.out:
        Path(cli.out).write_text(output, encoding='utf-8', newline='\n')
    else:
        sys.stdout.write(output)
    return 0


def main():
    p=argparse.ArgumentParser(epilog=contributor_help_text(),
                              formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--version',action='store_true')
    p.add_argument('--config');p.add_argument('--project');p.add_argument('--actor')
    p.add_argument('--out',help='write the command result to this path as UTF-8 instead of stdout')
    p.add_argument('args',nargs=argparse.REMAINDER);a=p.parse_args()
    if a.version:
        print(line(report(Path(__file__).resolve().parent, "client")))
        return 0
    args=a.args[1:] if a.args[:1]==['--'] else a.args
    # help is a contributor command, answered HERE and never sent to the endpoint
    # (kittrial-5bb.283): a worker asking for help must not need a server, and the endpoint's own
    # refusal is what this replaces. No command at all answers the same way.
    if not args or args[:1]==['help']:
        print(contributor_help_text())
        return 0
    if args[:2] == ['coordinator', 'owner-todos'] and help_requested(args[2:]):
        sys.stdout.write('usage: coordinator owner-todos add|inbox|seen|wait [options]\n'
                         'add: --file LOCAL-JSON --request-id ID\n'
                         'seen: name one or-ID\n'
                         'wait: --since FINGERPRINT --timeout 0..50\n'
                         'Requires a confined project key with owner-todos enrollment.\n')
        return 0
    if args[:2]==['coordinator','owner-facts'] and help_requested(args[2:]):
        sys.stdout.write('usage: coordinator owner-facts list [--subject-id ID] [--status current|history]\n'
                         '       [--type fact|decision] [--q TEXT] [--limit N] [--cursor CURSOR] [--json]\n'
                         'Requires a confined project key with owner-facts enrollment.\n')
        return 0
    if args[:2]==['coordinator','notes'] and help_requested(args[2:]):
        sys.stdout.write('usage: coordinator notes send|inbox|sent|reply|noted|wait [options]\n\n'
                         'send/reply: --to PROJECT --file LOCAL-FILE --request-id ID\n'
                         'reply/noted: name the cnote-ID; noted also needs --request-id ID\n'
                         'inbox/sent: --offset N --limit 1..50\n'
                         'wait: --since FINGERPRINT --timeout 0..50\n'
                         'Requires operator enrollment for this confined SSH principal; docs host-notes.\n')
        return 0
    if args[:1]==['capability'] and not (len(args)>1 and args[1] in CAPABILITY_ENDPOINT):
        if len(args)>1 and args[1]=='lookup' and a.config and a.project:
            return _capability_lookup(args[2:],json.loads(Path(a.config).read_text()),a.project,a.actor,a.out)
        if len(args)>1 and args[1] in ('validate','check'):
            if (not a.config or not a.project) and not any(token in ('--help','-h') for token in args):
                p.error('the following arguments are required: --config, --project')
            local_config = json.loads(Path(a.config).read_text()) if a.config else None
            if args[1]=='validate':
                return _capability_validate(args[2:],local_config,a.project,a.actor,a.out)
            return _capability_check(args[2:],local_config,a.project,a.actor,a.out)
        return _capability(args[1:],a.out)
    if (args[:2] == ['review', 'carry'] and len(args) > 2
            and args[2].split('=', 1)[0] not in ('--rounds', '--file', '-f', '--json')):
        return review_carry(args[2:], a)
    if args[:2]==['standards','inspect-commit']:
        return _standards_inspect_commit(args[2:],a.out)
    if args[:1]==['premerge']:
        # kittrial-5bb.750: answered by the client from the review read; not a native command.
        return premerge(args[1:],a)
    if ((not a.config or not a.project) and args[0] in contributor_command_names()
            and help_requested(args[1:])):
        sys.stdout.write(contributor_command_help(args[0]))
        return 0
    if not a.config or not a.project:
        p.error('the following arguments are required: --config, --project')
    # A command outside the contributor interface is answered, not refused with a pointer at the
    # operator's tool: the endpoint refuses it too, and this is the same answer without the round
    # trip (kittrial-5bb.283). Every name a contributor may type is in the table, including the
    # native subset the client passes through.
    if args[0] not in contributor_command_names():
        print(server_text(contributor_help_text(args[0])), file=sys.stderr)
        return 1
    if args[0]=='delivery':
        return _delivery_command()
    # wait blocks HERE, in the client, and polls the endpoint's wait read (kittrial-5bb.285);
    # the endpoint is therefore asked per poll, never for one blocking call, so an agent over
    # HTTP can use the same read.
    config_doc = json.loads(Path(a.config).read_text())
    if args[0]=='wait':
        return _wait_command(args[1:],config_doc,a.project,a.actor,a.out,
                             config_path=a.config)
    if args[0]=='files':
        return _files_command(args[1:],json.loads(Path(a.config).read_text()),a.project,a.actor)
    if args[0]=='trace':
        return _trace_command(args[1:],config_doc,a.project,a.actor,a.out)
    action='bd';path=None
    if args[:1]==['refresh']:action='refresh';args=[]
    elif args[:1]==['view']:
        action='view';path=args[1] if len(args)>1 else 'CURRENT.md';args=[]
    elif args[0] in CLIENT_ACTIONS:action=args.pop(0)
    if action=='standards' and '--out' in args:
        idx=args.index('--out')
        if idx+1>=len(args):raise ValueError('--out requires a path')
        a.out=args[idx+1]
        args=args[:idx]+args[idx+2:]
    document=temporary=None
    if action=='ref':
        args,document,temporary=_design_document_args(args)
    try:
        result=(request(config_doc,a.project,a.actor,args,action,path) if document is None else
                _send(config_doc,_wire(a.project,a.actor,args,action,path,document)))
    finally:
        if temporary:
            Path(temporary).unlink(missing_ok=True)
    if action=='coordinator' and args[:1]==['notes'] and result.get('returncode') and (
            'Unknown coordinator command' in (result.get('stderr') or '') or
            'outside the contributor interface' in (result.get('stderr') or '')):
        result['stderr']='Host notes require an updated endpoint and the enabled private service adapter.\n'
    output = result['stdout']
    # The server's time of a write that was carried out (kittrial-5bb.97): one line on standard
    # error, so that standard output is exactly what it was. An older endpoint sends none.
    written = result.get('server_time')
    if result['returncode'] == 0 and isinstance(written, str) and re.fullmatch(r'[0-9T:+.Z-]{20,40}', written):
        result['stderr'] = (result.get('stderr') or '') + 'server_time: %s\n' % written
    if action == 'session' and args[:1] == ['resume'] and result['returncode'] == 0:
        client = report(Path(__file__).resolve().parent, "client")
        try:
            payload = json.loads(output)
        except json.JSONDecodeError:
            raise RuntimeError('Invalid resume response; inspect state before retrying.') from None
        provenance = payload.get('provenance', {})
        kit = provenance.get('kit') if isinstance(provenance, dict) else None
        if not isinstance(kit, dict):
            kit = {"component": "kit", "version": "unknown",
                   "source_commit": "unknown", "path": "unknown"}
        client_source = client.get("source_commit", "unknown")
        kit_source = kit.get("source_commit", "unknown")
        kit_version = kit.get("version", "unknown")
        if kit_version == "unknown" or kit_source == "unknown":
            parity = "unknown"
        elif client["version"] != kit_version or (
                client_source != "unknown" and client_source != kit_source):
            parity = "mismatch"
        elif client_source == kit_source:
            parity = "match"
        else:
            parity = "unknown"
        payload["provenance"] = {"client": client, "kit": kit, "parity": parity}
        output = json.dumps(payload, ensure_ascii=False) + "\n"
    elif action == 'onboard' and result['returncode'] == 0:
        client = report(Path(__file__).resolve().parent, "client")
        output += line(client) + '\n'
        kit_versions = re.findall(r'Orchestra kit: version ([^,]+), source ([^\r\n]+)', output)
        kit_source = kit_versions[-1][1] if kit_versions else "unknown"
        if kit_versions and (kit_versions[-1][0] != client['version'] or
                             kit_source != client['source_commit']):
            output += ('Orchestra version mismatch: client=%s, kit=%s\n'
                       % (client['version'], kit_versions[-1][0]))
        parity = "unknown" if client["source_commit"] == "unknown" or kit_source == "unknown" else (
            "match" if client["source_commit"] == kit_source else "mismatch")
        output += 'Orchestra provenance parity: %s\n' % parity
    if a.out:
        # Client-owned capture: the result is written as UTF-8 without a BOM and
        # with LF line endings, so no shell redirection encoding (PowerShell 5.1
        # `>` writes UTF-16LE, or UTF-8 with a BOM when a profile sets Out-File
        # encoding) can corrupt it. A failed command writes no file and keeps its
        # error on stderr.
        if result['returncode'] == 0:
            with open(a.out,'w',encoding='utf-8',newline='') as capture:
                capture.write(output)
        sys.stderr.write(result['stderr']);return result['returncode']
    sys.stdout.write(output);sys.stdout.flush();sys.stderr.write(result['stderr']);return result['returncode']

if __name__=='__main__':
    # Keep redirected document/template output UTF-8 on Windows as well as POSIX.
    # The remote transport already decodes UTF-8; the terminal pipe must not
    # silently re-encode it using the workstation's legacy code page.
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    try:sys.exit(main())
    except (ValueError,RuntimeError,OSError) as e:raise SystemExit(str(e))
