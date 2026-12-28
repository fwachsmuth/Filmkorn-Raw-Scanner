from pathlib import Path
import tempfile, os, sys, struct, subprocess, shutil, time
if os.name != "nt":
    import fcntl
from check_dng_normalize import fixture, TOOL
sys.path.insert(0, str(TOOL.parent))
import filmkorn_dng_normalize as writer

base = Path(os.environ.get('FK_TEST_DIR', 'build/dng-tool')).resolve()
exfat = "--exfat" in sys.argv or bool(os.environ.get('FK_EXFAT'))
work = Path(tempfile.mkdtemp(dir=os.environ.get("FK_TEST_VOLUME", base), prefix='trial-'))
print('Disposable fixtures',work,flush=True)
dng = '00000001.dng'
two, offsets = fixture()
head = bytearray(two[:4096])
for i in range(struct.unpack_from('<H',head,8)[0]):
    p = 10 + i*12
    tag = struct.unpack_from('<H',head,p)[0]
    if tag in (256,257,279):
        struct.pack_into('<I',head,p+8,{256:4056,257:3040,279:4056*3040*3//2}[tag])
four = bytes(head)+two[4096:]*4

def run(action, src, dest=None, expected=0, **env):
    cmd = [base/('test.exe' if os.name == 'nt' else 'test'),action,src]+([dest] if dest else [])
    r = subprocess.run(cmd, text=True, encoding="utf-8", capture_output=True, env=dict(os.environ, **env))
    if r.returncode != expected:
        raise AssertionError((cmd,env,expected,r.returncode,r.stdout,r.stderr))
    return r.stdout+r.stderr

def roll(name,data=two,n=1):
    p=work/name
    p.mkdir(parents=True)
    for i in range(1,n+1):
        (p/f'{i:08}.dng').write_bytes(data)
    return p

# The Mac copy destination requires exclusive rename. FSKit exFAT
# supports reading and fixing originals but lacks that operation.
output = Path(tempfile.mkdtemp(dir=base)) if exfat and os.name != 'nt' else work

def destination(name):
    p=(output if (name.endswith(' Copy') or name.startswith('dest-') or name in ('batch','no-space')) else work)/name
    p.mkdir()
    return p

if '--demo' in sys.argv:
    roll('Collection/Roll A/frames',two,2)
    roll('Collection/Roll B/frames',four,2)
    destination('Collection Copy')
    sys.exit()

if '--large' in sys.argv or '--ui' in sys.argv:
    n=80000 if '--large' in sys.argv else 220
    folder=destination('Large roll')
    start=time.monotonic()
    # Use APFS clones only for this simulated workload. Each entry is a
    # distinct regular file with real pixels and a real file size. Never fall
    # back to writing hundreds of GB if the test volume lacks clone support.
    import ctypes
    clone = ctypes.CDLL(None,use_errno=True).clonefile
    clone.argtypes = [ctypes.c_char_p,ctypes.c_char_p,ctypes.c_uint32]
    seed=work/'fixture.bin'
    seed.write_bytes(two)
    available=shutil.disk_usage(work).free
    try:
        for i in range(n):
            name=folder/f'{i:08}.dng'
            if clone(os.fsencode(seed),os.fsencode(name),0):
                raise OSError(ctypes.get_errno(),'Cannot clone fixture')
            if i%64==0 and available-shutil.disk_usage(work).free>1024**3:
                raise RuntimeError('Test volume free space fell by more than 1 GiB.')
        print('Cloned fixtures',n,'logical size',len(two)*n,'creation seconds',
              time.monotonic()-start,flush=True)
        start=time.monotonic()
        stats=run('check',folder)
        assert 'eligible='+str(n)+' ' in stats
        print(stats,'check seconds',time.monotonic()-start,flush=True)
    finally:
        seed.unlink()
        if '--large' in sys.argv:
            shutil.rmtree(folder)
    if '--ui' in sys.argv:
        roll('Roll 07',two,8)
        roll('Collection/Roll A/frames',two,2)
        roll('Collection/Roll B/frames',four,2)
        destination('Corrected')
        destination('Resume')
        destination('Collection Copy')
    sys.exit()

def reference(src,name):
    out=output/name
    subprocess.run([sys.executable,'-B',TOOL,src,out],check=True,capture_output=True)
    return (out/'frames'/dng).read_bytes()

for name,data in [('2K',two),('4K',four)]:
    writer.inspect(data[:4096],len(data))
    damaged = roll(name+' damaged',data)
    for fault in ('fraction','offset','truncated'):
        header=bytearray(data[:4096])
        if fault=='fraction':
            struct.pack_into('<I',header,offsets[33434]+4,0)
        if fault=='offset':
            for index in range(struct.unpack_from('<H',header,8)[0]):
                pos=10+12*index
                if struct.unpack_from('<H',header,pos)[0]==50721:
                    struct.pack_into('<I',header,pos+8,0xfffffff8)
        bad=header+data[4096:-1 if fault=='truncated' else None]
        try:
            writer.inspect(bad[:4096],len(bad))
        except ValueError:
            pass
        else:
            raise AssertionError((name,fault))
        (damaged/dng).write_bytes(bad)
        assert 'bad=1' in run('check',damaged,expected=1)
    src=roll(name,data,2)
    ref=reference(src,name+' CLI')
    dest=destination(name+' Copy')
    print(run('copy',src,dest),flush=True)
    assert (dest/'frames'/dng).read_bytes()==ref
    assert (src/dng).read_bytes()==data
    assert 'ready=2' in run('check',dest/'frames')
    run('correct',dest/'frames',expected=1)
    run('correct',src)
    assert (src/dng).read_bytes()==ref
    run('restore',src)
    assert (src/dng).read_bytes()==data
    run('correct',src)
    run('restore',src)
    print(name,'passed',flush=True)

# Scanner 1.4 writes a camera model and a full 16-byte raw ID. Earlier
# scanners used a timestamp, which can be shorter than 16 bytes.
model = "RaspberryPi imx477"
recent, positions = fixture(model=model)
recent = bytearray(recent)
for tag, payload in writer.EDITS.items():
    pos = positions[tag]
    recent[pos:pos+len(payload)] = payload
fresh = roll('New scanner', recent)
assert 'ready=1' in run('check',fresh)
run('correct',fresh,expected=1)
assert (fresh/dng).read_bytes() == recent
legacy = roll('Short ID',fixture(uid=b'12345678901')[0])
assert 'eligible=1' in run('check',legacy)
run('correct',legacy)
assert 'ready=1' in run('check',legacy)
run('restore',legacy)
assert (legacy/dng).read_bytes() == fixture(uid=b'12345678901')[0]
for label,frame in [('Wrong model',fixture(model='RaspberryPi imx478')[0]),
                    ('Short new ID',fixture(model=model,uid=b'12345678901')[0])]:
    assert 'unsupported=1' in run('check',roll(label,frame),expected=1)
print('Camera model and legacy and current frame IDs passed',flush=True)

# Compare real header layouts only on new disposable copies of the permitted samples.
samples=Path('build/legacy-wb-1215/verify-originals')
if samples.is_dir() and not exfat:
    for item in sorted(samples.glob('*.dng')):
        s=destination('sample-'+item.stem)
        shutil.copyfile(item,s/dng)
        expected=reference(s,'reference-'+item.stem)
        original=(s/dng).read_bytes()
        run('correct',s)
        assert (s/dng).read_bytes()==expected
        run('restore',s)
        assert (s/dng).read_bytes()==original
    print('Local sample copies passed',flush=True)

for stage in ['record','published','intent','matrix','neutral','profile','flushed','verified','complete','torn']:
    for op in ['correct','restore']:
        if op=='restore' and stage in ('record','published'): continue
        s=roll(stage+op,two,2)
        if op=='restore': run('correct',s)
        args={'FK_TORN':'1'} if stage=='torn' else {'FK_STOP':stage}
        run(op,s,expected=86,**args)
        if stage!='complete': run(op,s)
        if op=='correct':
            assert (s/dng).read_bytes()==(output/'2K CLI/frames'/dng).read_bytes()
            run('restore',s)
        assert all(f.read_bytes()==two for f in s.glob('[0-9]*.dng'))
    print('Restart passed at',stage,flush=True)

if exfat:
    s=roll('checkpoint',two,2)
    run('correct',s,expected=86,FK_SLOT='yes')
    run('correct',s)
    run('restore',s,expected=86,FK_SLOT='yes')
    run('restore',s)
    assert all(f.read_bytes()==two for f in s.glob('[0-9]*.dng'))
    journal=next((s/'Filmkorn Recovery').glob('*.fkx'))
    with journal.open('r+b') as file:
        file.write(bytes(8192))
    run('correct',s,expected=1)
    assert (s/dng).read_bytes()==two
    print('Interrupted and damaged exFAT checkpoints passed',flush=True)

for stage in ['intent','matrix','neutral','profile','flushed','verified']:
    s=roll('reverse-'+stage,two,2)
    run('correct',s,expected=1,FK_FULL=stage)
    run('restore',s)
    assert (s/dng).read_bytes()==two
    run('correct',s)
    run('restore',s,expected=1,FK_FULL=stage)
    run('correct',s)
    run('restore',s)
    assert (s/dng).read_bytes()==two
print('Simulated disk-full and direction reversals passed',flush=True)

for stage in ['copyStage','copyRecord','copyWrite','copyPublish','cancel']:
    s=roll('src-'+stage,two,3)
    dst=destination('dest-'+stage)
    if stage=='cancel':
        run('copy',s,dst,expected=1,FK_CANCEL='Copying and verifying')
    else:
        run('copy',s,dst,expected=86,FK_STOP=stage)
    assert not (dst/'frames').exists()
    run('copy',s,dst)
    t=(dst/'frames'/dng).stat().st_mtime_ns
    run('copy',s,dst)
    assert (dst/'frames'/dng).stat().st_mtime_ns==t
    (dst/'frames'/dng).write_bytes(b'damaged')
    run('copy',s,dst,expected=1)
    assert (dst/'frames'/dng).read_bytes()==b'damaged'
print('Copy restart and verified resume passed',flush=True)

s=roll('cancel-correct',two,3)
run('correct',s,FK_CANCEL='Correcting and verifying',expected=1)
run('restore',s)
assert all(f.read_bytes()==two for f in s.glob('[0-9]*.dng'))
run('correct',s)
run('restore',s,FK_CANCEL='Restoring and verifying',expected=1)
run('restore',s)
assert all(f.read_bytes()==two for f in s.glob('[0-9]*.dng'))

s=roll('refuse')
empty=destination('no-space')
run('copy',s,empty,FK_NOSPACE='yes',expected=1)
assert not list(empty.iterdir())
run('copy',s,empty,FK_SWAP='yes',expected=1)
assert not list(empty.iterdir())
with (s/dng).open('rb') as locked:
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(locked.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(locked,fcntl.LOCK_EX)
    run('correct',s,expected=1)
assert not (s/'Filmkorn Recovery').exists()
print('Held lock, disk space and replaced destination passed',flush=True)
run('copy',s,s,expected=1)
run('copy',s,destination('refuse/sub'),expected=1)
run('copy',s,work,expected=1)
unrelated=destination('unrelated')
(unrelated/'abc').write_text('leave me alone')
run('copy',s,unrelated,expected=1)
assert (unrelated/'abc').read_text()=='leave me alone'
for problem in ['film.XMP','00000003.dng']:
    (s/problem).write_bytes(two)
    run('check',s,expected=1)
    (s/problem).unlink()
if not exfat:
    if os.name == 'nt':
        subprocess.run(['cmd','/c','mklink','/J',s/'link',empty],check=True)
        run('check',s,expected=1)
        (s/'link').rmdir()
    else:
        (s/'link').symlink_to(s/dng)
        run('check',s,expected=1)
        (s/'link').unlink()
    os.link(s/dng,work/'hardlink')
    run('check',s,expected=1)
    (work/'hardlink').unlink()
run('correct',s,expected=1,FK_MUTATE='yes')
assert not (s/'Filmkorn Recovery').exists()
(s/dng).write_bytes(two[:-3])
assert 'bad=1' in run('check',s,expected=1)
# A malformed TIFF offset must fail before addition on 32-bit Windows.
overflow=bytearray(two)
for i in range(struct.unpack_from('<H',overflow,8)[0]):
    tag=10+i*12
    if struct.unpack_from('<H',overflow,tag)[0]==50721:
        struct.pack_into('<I',overflow,tag+8,0xfffffff8)
(s/dng).write_bytes(overflow)
assert 'bad=1' in run('check',s,expected=1)
broken=bytearray(two)
struct.pack_into('<ii',broken,offsets[50730],0,1)
(s/dng).write_bytes(broken)
run('check',s,expected=1)
(s/dng).write_bytes(two)
if exfat and os.name != 'nt':
    import stat
    os.chflags(s/dng,stat.UF_IMMUTABLE)
else:
    (s/dng).chmod(0o444)
assert 'writable=0' in run('check',s)
run('correct',s,expected=1)
if exfat and os.name != 'nt':
    os.chflags(s/dng,0)
else:
    (s/dng).chmod(0o644)
run('correct',s)
record=next(f for f in (s/'Filmkorn Recovery').iterdir() if not f.name.startswith('._'))
old=record.read_bytes()
corrected=(s/dng).read_bytes()
wrong=record.with_name(record.name[:-1]+('b' if record.name[-1]=='a' else 'a'))
record.rename(wrong)
run('restore',s,expected=1)
wrong.rename(record)
record.write_bytes(old[:-5])
run('restore',s,expected=1)
record.unlink()
run('restore',s,expected=1)
assert (s/dng).read_bytes()==corrected
record.write_bytes(old)
# Keep the same allocation on exFAT. Truncation can replace the file ID.
def last_byte(value):
    with (s/dng).open('r+b') as file:
        file.seek(-1, os.SEEK_END)
        file.write(value)
last_byte(b'!')
run('restore',s,expected=1)
last_byte(corrected[-1:])
shutil.copytree(s,work/'wrong-volume')
run('restore',work/'wrong-volume',expected=1)
run('restore',s)
assert (s/dng).read_bytes()==two
print('Conflicts, changed input, missing/damaged recovery and identity checks passed',flush=True)

parts=destination('Segmented roll')
for part,frames in ((1,(9999,10000)),(2,(10001,10002))):
    folder=parts/f'Part {part:02d}'
    folder.mkdir()
    (folder/'.filmkorn-roll').write_text('a'*32)
    for frame in frames:
        (folder/f'R001-P{part:02d}_{frame:08d}.dng').write_bytes(two)
partsCopy=destination('Segmented Copy')
assert 'folders=2' in run('copy',parts,partsCopy,FK_TREE='1')
for frame in parts.glob('Part */*.dng'):
    assert (partsCopy/'Scans'/frame.relative_to(parts)).read_bytes()==corrected

interleaved=roll('interleaved')
(interleaved/'00000003.dng').write_bytes(two)
roll('interleaved/00000002')
assert 'missing frame' in run('check',interleaved,FK_TREE='1',expected=1)
tree=destination('tree')
a=roll('tree/2K roll/frames',two,2)
b=roll('tree/4K roll/frames',four,2)
c=roll('tree/Ready',corrected)
dst=destination('batch')
assert 'folders=3' in run('check',tree,FK_TREE='1')
(b/'00000003.dng').write_bytes(two)
run('copy',tree,dst,FK_TREE='1',expected=1)
assert not list(dst.iterdir())
(b/'00000003.dng').unlink()
run('copy',tree,dst,FK_TREE='1')
assert (dst/'Scans/2K roll/frames'/dng).read_bytes()==corrected
assert (dst/'Scans/4K roll/frames'/dng).read_bytes()==ref
assert (dst/'Scans/Ready'/dng).read_bytes()==corrected
stamp=(c/dng).stat().st_mtime_ns
if os.name == 'nt':
    with subprocess.Popen([base/'test.exe','hold',tree], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as lock:
        assert lock.stdout.readline().strip() == b'locked'
        run('check',a,expected=1)
        lock.communicate(b'x', timeout=10)
    with subprocess.Popen([base/'test.exe','read',tree], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as lock:
        assert lock.stdout.readline().strip() == b'locked'
        run('check',a)
        run('correct',tree,FK_TREE='1',expected=1)
        assert not (tree/'Filmkorn Recovery').exists()
        lock.communicate(b'x', timeout=10)
else:
    fd=os.open(tree,os.O_RDONLY)
    fcntl.flock(fd,fcntl.LOCK_EX)
    run('check',a,expected=1)
    os.close(fd)
run('correct',tree,FK_TREE='1',FK_STOP='matrix',expected=86)
assert 'containing the recovery' in run('correct',a,expected=1)
run('correct',tree)
run('restore',tree)
assert (a/dng).read_bytes()==two and (b/dng).read_bytes()==four
assert (c/dng).stat().st_mtime_ns==stamp
print('Recursive copy, mixed resolutions across folders, crash resume and restore passed',flush=True)

# Pause at a phase boundary in the test driver rather than racing the OS.
def during(stage, action, src, dest, probe, expected=0, **env):
    cmd = [base/('test.exe' if os.name == 'nt' else 'test'), action, src]
    if dest:
        cmd.append(dest)
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, encoding='utf-8',
                          env=dict(os.environ, FK_PAUSE=stage, **env)) as job:
        try:
            for line in job.stdout:
                if line.strip() == 'paused':
                    break
            else:
                raise AssertionError((cmd,stage,job.stderr.read()))
            probe()
            stdout, stderr = job.communicate('x', timeout=60)
            assert job.returncode == expected, (cmd,stage,job.returncode,stdout,stderr)
            return stderr
        finally:
            if job.poll() is None:
                job.kill()

independent=roll('independent',two,2)
if output == work:
    owner=work/'owner'
    originals=roll('owner/roll',two,2)
    nested=owner/'empty'
    nested.mkdir()
    def refuse_nested():
        for op in ('dest','copy'):
            run(op,independent,nested,expected=1)
            assert not list(nested.iterdir())
    # A picker check can succeed before another process begins writing.
    run('dest',independent,nested)
    during('Preparing recovery','correct',owner,None,refuse_nested,FK_TREE='1')
    refuse_nested()
    run('restore',owner,FK_STOP='matrix',expected=86)
    refuse_nested()
    run('restore',owner)
    refuse_nested()
    assert all(f.read_bytes()==two for f in originals.glob('*.dng'))

    # Reverse the order. The copy holds its ancestor through publication.
    other=work/'other'
    old=roll('other')
    target=other/'empty'
    target.mkdir()
    def refuse_parent():
        # A recursive scan can refuse the new workspace immediately.
        # A flat scan sees only its own frames and must still hit the lock.
        run('correct',other,FK_TREE='1',expected=1)
        message=run('correct',other,expected=1)
        assert 'busy' in message.lower(), message
        assert not (other/'Filmkorn Recovery').exists() and (old/dng).read_bytes()==two
    during('Verifying output folder','copy',independent,target,refuse_parent)
    assert (target/'frames'/dng).read_bytes()==corrected
    print('Destination guards passed in both orders and all recovery states',flush=True)

partial=destination('dest-partial')
run('copy',tree,partial,FK_TREE='1',FK_STOP='copyPublish',expected=86)
for path in [partial/'Filmkorn Incomplete',partial/'Filmkorn Incomplete/2K roll/frames']:
    assert 'resume' in run('check',path,expected=1,FK_TREE='1')
run('copy',tree,partial,FK_TREE='1')
assert 'ready=2' in run('check',partial/'Scans/2K roll/frames')
print('Incomplete staging root and descendant refused, published copy accepted',flush=True)

# Failure and process exit between the directory rename and the last checks.
# A recursive copy must also refuse direct access to an inner sequence.
for recursive in (False, True):
    scan=tree if recursive else independent
    name='Scans' if recursive else 'frames'
    sub=Path('2K roll/frames') if recursive else Path('.')
    for crash in (False, True):
        dest=destination(f'dest-move-{recursive}-{crash}')
        stop={'FK_STOP':'copyRenamed'} if crash else {'FK_FULL':'copyRenamed'}
        run('copy',scan,dest,expected=86 if crash else 1,**stop)
        folder=dest/(name if crash else 'Filmkorn Incomplete')
        assert folder.is_dir() and (dest/name).exists()==crash
        assert (dest/'Filmkorn Copy Incomplete.fkc').is_file()
        assert 'resume' in run('check',folder/sub,expected=1)
        if crash:
            # Even a direct reopen after a crash cannot bless a bad copy.
            f=folder/sub/dng
            with f.open('r+b') as t:
                t.seek(-1,os.SEEK_END)
                t.write(bytes([corrected[-1]^1]))
            assert 'new empty destination' in run('copy',scan,dest,expected=1)
            assert 'resume' in run('check',folder/sub,expected=1)
            with f.open('r+b') as t:
                t.seek(-1,os.SEEK_END)
                t.write(corrected[-1:])
        run('copy',scan,dest)
        assert not (dest/'Filmkorn Copy Incomplete.fkc').exists()
        assert (dest/'Filmkorn Copy.fkc').is_file()
        assert 'ready=2' in run('check',dest/name/sub)
        assert (dest/name/sub/dng).read_bytes()==corrected
print('Flat and recursive copy failure, crash after rename and verified resume passed',flush=True)

def flip_raw(path):
    with path.open('r+b') as file:
        file.seek(-1,os.SEEK_END)
        byte=file.read(1)[0]
        file.seek(-1,os.SEEK_END)
        file.write(bytes([byte ^ 1]))

for op in ('correct','restore'):
    run(op,tree)
    for frame in [a/dng,c/dng]:
        flip_raw(frame)
        assert 'recovery hashes' in run('check',tree,expected=1)
        flip_raw(frame)
        run('check',tree)
print('Reopen checks all recovery hashes including ready and restored frames',flush=True)

if exfat:
    for op in ('correct','restore'):
        frame=a/dng if op=='correct' else c/dng
        during('Verifying final contents',op,tree,None,lambda:flip_raw(frame),expected=1)
        flip_raw(frame)
        assert 'pending=1' in run('check',tree)
        run(op,tree)
    assert (a/dng).read_bytes()==two and (c/dng).read_bytes()==corrected
    late=destination('dest-late')
    during('Verifying final contents','copy',independent,late,
           lambda:flip_raw(independent/dng),expected=1)
    assert not (late/'frames').exists()
    flip_raw(independent/dng)
    if os.name=='nt':
        for resume in (False,True):
            late=destination('dest-derivative-'+str(resume))
            if resume:
                run('copy',independent,late,FK_STOP='copyPublish',expected=86)
            frame=late/'Filmkorn Incomplete'/dng
            during('Verifying output folder','copy',independent,late,
                   lambda:flip_raw(frame),expected=1)
            assert not (late/'frames').exists()
            flip_raw(frame)
            run('copy',independent,late)
            assert (late/'frames'/dng).read_bytes()==corrected
    print('Late exFAT changes refused before completion and publication',flush=True)

shutil.rmtree(work)
if output != work:
    shutil.rmtree(output)
