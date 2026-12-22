# สร้างสติ๊กเกอร์ LINE ด้วย ComfyUI (Qwen-Image + Qwen-Image-Edit) บนเครื่อง ai-server
#
#   ai stickers mascot            สร้างมาสคอตให้เลือก 4 แบบ
#   ai stickers set <รูปมาสคอต>    สร้างสติ๊กเกอร์ทั้งชุดจากมาสคอตที่เลือก (ใส่ข้อความไทย ทำพื้นใส ย่อตามสเปก LINE)
#   ai stickers edit <รูป> --prompt "..."  แก้รูปตามคำสั่ง เช่น เปลี่ยนตัวหนังสือบนตัวมาสคอต
#   ai stickers text <โฟลเดอร์>    ใส่ข้อความใหม่ให้ชุดเดิม โดยไม่วาดรูปใหม่ (ไม่ใช้การ์ดจอ)
#
# ตัวเลือก: --now ไม่ต้องรอช่วงว่างของ routine, --only 1,5,9 ทำเฉพาะภาพที่เลือก
# ระหว่างวาด สคริปต์จะหยุด LM Studio (โมเดลแชทกับโมเดลวาดรูปใช้การ์ดจอพร้อมกันไม่ได้) แล้วเปิดกลับให้เองเมื่อเสร็จ
import argparse, datetime, json, os, random, shutil, subprocess, sys, time, urllib.parse, urllib.request, uuid, zipfile

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.stdout.reconfigure(encoding='utf-8', errors='replace')
HERE = os.path.dirname(os.path.abspath(__file__))
AI_ROOT = r'C:\ai'
LOCK = os.path.join(AI_ROOT, 'gpu-busy.lock')
LMS = os.path.join(os.environ.get('USERPROFILE', ''), r'.lmstudio\bin\lms.exe')
COMFY = 'http://127.0.0.1:8188'

# สเปก LINE Creators Market
STICKER_W, STICKER_H, MARGIN = 370, 320, 10
MAIN_SIZE = (240, 240)
TAB_SIZE = (96, 74)


def log(msg):
    line = f'{datetime.datetime.now():%H:%M:%S} {msg}'
    print(line, flush=True)
    try:
        with open(os.path.join(AI_ROOT, 'logs', 'stickers.log'), 'a', encoding='utf-8') as f:
            f.write(f'{datetime.date.today()} {line}\n')
    except OSError:
        pass


# ---------- ComfyUI ----------

def http(method, path, data=None, ctype='application/json', timeout=60):
    req = urllib.request.Request(COMFY + path, data=data, method=method)
    if data is not None:
        req.add_header('Content-Type', ctype)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def upload_image(path):
    boundary = uuid.uuid4().hex
    name = f'gs_{uuid.uuid4().hex[:8]}.png'
    with open(path, 'rb') as f:
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
                f'Content-Type: image/png\r\n\r\n').encode() + f.read() + \
               f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n--{boundary}--\r\n'.encode()
    res = json.loads(http('POST', '/upload/image', body, f'multipart/form-data; boundary={boundary}'))
    return res['name']


def run_graph(graph, out_paths, timeout=900):
    """ส่ง workflow ให้ ComfyUI แล้วเก็บรูปที่ได้ไว้ตาม out_paths (เรียงตามลำดับรูปใน batch)"""
    pid = json.loads(http('POST', '/prompt', json.dumps({'prompt': graph, 'client_id': 'gs-stickers'}).encode()))['prompt_id']
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(2)
        h = json.loads(http('GET', f'/history/{pid}'))
        if pid not in h:
            continue
        st = h[pid].get('status', {})
        if st.get('status_str') == 'error':
            raise RuntimeError(f'ComfyUI error: {json.dumps(st.get("messages", []), ensure_ascii=False)[:800]}')
        imgs = [i for o in h[pid]['outputs'].values() for i in o.get('images', [])]
        if not imgs:
            continue
        for img, dst in zip(imgs, out_paths):
            q = urllib.parse.urlencode({'filename': img['filename'], 'subfolder': img['subfolder'], 'type': img['type']})
            with open(dst, 'wb') as f:
                f.write(http('GET', f'/view?{q}', timeout=120))
        return time.time() - t0
    raise TimeoutError('ComfyUI ใช้เวลานานเกินไป')


def base_nodes(m, unet, lora, edit):
    g = {
        '1': {'class_type': 'UNETLoader', 'inputs': {'unet_name': unet, 'weight_dtype': 'default'}},
        '2': {'class_type': 'LoraLoaderModelOnly', 'inputs': {'model': ['1', 0], 'lora_name': lora, 'strength_model': 1.0}},
        '3': {'class_type': 'ModelSamplingAuraFlow', 'inputs': {'model': ['2', 0], 'shift': m['shift']}},
        '4': {'class_type': 'CLIPLoader', 'inputs': {'clip_name': m['text_encoder'], 'type': 'qwen_image'}},
        '5': {'class_type': 'VAELoader', 'inputs': {'vae_name': m['vae']}},
    }
    model = ['3', 0]
    if edit:
        g['3b'] = {'class_type': 'CFGNorm', 'inputs': {'model': ['3', 0], 'strength': 1.0}}
        model = ['3b', 0]
    return g, model


def sampler(model, seed, steps, pos, neg, latent):
    return {'class_type': 'KSampler', 'inputs': {
        'model': model, 'seed': seed, 'steps': steps, 'cfg': 1.0, 'sampler_name': 'euler',
        'scheduler': 'simple', 'positive': pos, 'negative': neg, 'latent_image': latent, 'denoise': 1.0}}


def graph_t2i(m, prompt, seed, batch):
    g, model = base_nodes(m, m['t2i_unet'], m['t2i_lora'], edit=False)
    g['6'] = {'class_type': 'CLIPTextEncode', 'inputs': {'clip': ['4', 0], 'text': prompt}}
    g['7'] = {'class_type': 'CLIPTextEncode', 'inputs': {'clip': ['4', 0], 'text': ''}}
    g['8'] = {'class_type': 'EmptySD3LatentImage', 'inputs': {'width': m['size'], 'height': m['size'], 'batch_size': batch}}
    g['9'] = sampler(model, seed, m['steps'], ['6', 0], ['7', 0], ['8', 0])
    g['10'] = {'class_type': 'VAEDecode', 'inputs': {'samples': ['9', 0], 'vae': ['5', 0]}}
    g['11'] = {'class_type': 'SaveImage', 'inputs': {'images': ['10', 0], 'filename_prefix': 'gs_sticker/mascot'}}
    return g


def graph_edit(m, image_name, prompt, seed):
    g, model = base_nodes(m, m['edit_unet'], m['edit_lora'], edit=True)
    g['12'] = {'class_type': 'LoadImage', 'inputs': {'image': image_name}}
    g['13'] = {'class_type': 'ImageScaleToTotalPixels', 'inputs': {
        'image': ['12', 0], 'upscale_method': 'lanczos', 'megapixels': 1.0, 'resolution_steps': 16}}
    g['6'] = {'class_type': 'TextEncodeQwenImageEditPlus', 'inputs': {'clip': ['4', 0], 'prompt': prompt, 'vae': ['5', 0], 'image1': ['13', 0]}}
    g['7'] = {'class_type': 'TextEncodeQwenImageEditPlus', 'inputs': {'clip': ['4', 0], 'prompt': '', 'vae': ['5', 0], 'image1': ['13', 0]}}
    g['14'] = {'class_type': 'VAEEncode', 'inputs': {'pixels': ['13', 0], 'vae': ['5', 0]}}
    g['9'] = sampler(model, seed, m['steps'], ['6', 0], ['7', 0], ['14', 0])
    g['10'] = {'class_type': 'VAEDecode', 'inputs': {'samples': ['9', 0], 'vae': ['5', 0]}}
    g['11'] = {'class_type': 'SaveImage', 'inputs': {'images': ['10', 0], 'filename_prefix': 'gs_sticker/pose'}}
    return g


# ---------- การ์ดจอ: หยุด LM Studio ระหว่างวาด แล้วเปิดกลับ ----------

def lms(*args, timeout=300):
    r = subprocess.run([LMS, *args], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout)
    return (r.stdout or '') + (r.stderr or '')


def wait_for_gap(cfg):
    """รอช่วงที่ routine สแกน Facebook ไม่รัน (นาทีที่ 38-50 ของชั่วโมง) และโมเดลแชทว่าง"""
    lo, hi = cfg['gap_minutes']
    while True:
        now = datetime.datetime.now()
        if lo <= now.minute <= hi:
            ps = lms('ps', timeout=30)
            if 'PROCESSING' not in ps and 'GENERATING' not in ps:
                return
            log('โมเดลแชทกำลังทำงานอยู่ รอ 1 นาที')
        else:
            log(f'รอช่วงว่างของ routine (นาทีที่ {lo}-{hi}) ตอนนี้ {now:%H:%M}')
        time.sleep(60)


class GpuForImages:
    def __enter__(self):
        with open(LOCK, 'w') as f:
            f.write(str(os.getpid()))
        log('หยุด LM Studio ชั่วคราวเพื่อคืนการ์ดจอ')
        lms('unload', '--all')
        lms('server', 'stop')
        return self

    def __exit__(self, *exc):
        try:
            http('POST', '/free', json.dumps({'unload_models': True, 'free_memory': True}).encode())
        except Exception as e:
            log(f'คืน VRAM จาก ComfyUI ไม่สำเร็จ: {e}')
        log('เปิด LM Studio และโหลดโมเดลแชทกลับ')
        lms('server', 'start')
        ps1 = os.path.join(AI_ROOT, 'scripts', 'ai.ps1')
        subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ps1, 'load-model'],
                       capture_output=True, timeout=600)
        try:
            os.remove(LOCK)
        except OSError:
            pass
        log('โมเดลแชทกลับมาแล้ว: ' + ' '.join(lms('ps', timeout=30).split()[-12:]))
        return False


# ---------- ตัดพื้นเขียว ใส่ขอบขาว ใส่ข้อความ ----------

def cutout(img, key='green'):
    """ลบพื้นหลังสีเขียว (หรือ magenta เมื่อตัวละครมีสีเขียว) คืนรูป RGBA ที่ครอปเฉพาะตัวละคร"""
    a = np.asarray(img.convert('RGB')).astype(np.int16)
    if key == 'magenta':  # สลับช่องสีให้ magenta ทำตัวเหมือนเขียว แล้วใช้สูตรเดิม
        r0, g0, b0 = a[..., 0], a[..., 1], a[..., 2]
        r, g, b = g0, np.minimum(r0, b0), g0
    else:
        r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mx = np.maximum(r, b)
    spill = g - mx
    # รวมเงาเขียวเข้มใต้เท้าด้วย (เช่น 10,60,15) โดยดูว่าเขียวเด่นกว่าแดง/น้ำเงินชัดเจน
    loose = (g > 35) & (spill > 22) & (g * 10 > mx * 13 + 100)
    pure = (g > 150) & (r < 120) & (b < 120) & (spill > 80)

    # พื้นหลัง = สีเขียวที่ต่อถึงขอบภาพ + สีเขียวสดที่ถูกล้อมไว้ (เช่นช่องระหว่างแขนกับตัว)
    m = Image.fromarray((loose * 255).astype(np.uint8)).copy()  # copy: รูปจาก numpy อาจเขียนไม่ได้ ทำให้ floodfill ไม่ทำงาน
    h, w = loose.shape
    px = m.load()
    for x in range(w):
        for y in (0, h - 1):
            if px[x, y] == 255:
                ImageDraw.floodfill(m, (x, y), 128)
    for y in range(h):
        for x in (0, w - 1):
            if px[x, y] == 255:
                ImageDraw.floodfill(m, (x, y), 128)
    bg = (np.asarray(m) == 128) | pure

    alpha = Image.fromarray(np.where(bg, 0, 255).astype(np.uint8))
    alpha = alpha.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.GaussianBlur(0.8))

    # ลดเงาสีเขียวที่ติดขอบตัวละคร
    near = np.asarray(Image.fromarray((bg * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(9))) > 0
    a2 = a.copy()
    fix = near & (spill > 0)
    if key == 'magenta':
        a2[..., 0] = np.where(fix, a[..., 0] - spill, a[..., 0])
        a2[..., 2] = np.where(fix, a[..., 2] - spill, a[..., 2])
    else:
        a2[..., 1] = np.where(fix, np.maximum(r, b), g)
    out = Image.fromarray(a2.clip(0, 255).astype(np.uint8)).convert('RGBA')
    out.putalpha(alpha)
    box = alpha.point(lambda v: 255 if v > 40 else 0).getbbox()
    return out.crop(box) if box else out


def add_outline(rgba, px):
    """ขอบขาวรอบตัวละครแบบสติ๊กเกอร์ (px 0 = ไม่มีขอบ)"""
    if px <= 0:
        return rgba
    pad = px + 2
    w, h = rgba.size
    canvas = Image.new('RGBA', (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
    canvas.paste(rgba, (pad, pad), rgba)
    grown = canvas.getchannel('A').point(lambda v: 255 if v > 60 else 0)
    left = px
    while left > 0:
        step = min(left, 12)
        grown = grown.filter(ImageFilter.MaxFilter(step * 2 + 1))
        left -= step
    grown = grown.filter(ImageFilter.GaussianBlur(max(0.6, px / 12)))
    white = Image.new('RGBA', canvas.size, (255, 255, 255, 0))
    white.putalpha(grown)
    white.alpha_composite(canvas)
    return white


def fit(img, max_w, max_h):
    s = min(max_w / img.width, max_h / img.height)
    return img.resize((max(1, round(img.width * s)), max(1, round(img.height * s))), Image.LANCZOS)


def render_text(t, text, size):
    """ให้ Windows (GDI+) วาดข้อความ เพราะ Pillow บนเครื่องนี้วางสระบน/วรรณยุกต์ไทยซ้อนกัน"""
    out = os.path.join(os.environ.get('TEMP', HERE), f'gs_text_{uuid.uuid4().hex[:8]}.png')
    subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', os.path.join(HERE, 'thaitext.ps1'),
                    '-Text', text, '-Out', out, '-Font', t['font'], '-Size', str(size),
                    '-Color', t['color'], '-StrokeColor', t['stroke_color'], '-Stroke', str(t['stroke'])],
                   check=True, capture_output=True, timeout=60)
    img = Image.open(out).convert('RGBA')
    img.load()
    os.remove(out)
    return img


def text_layer(cfg, text, max_w):
    """ข้อความไทยตัวหนา ขอบขาวหนา ย่อให้พอดีความกว้าง"""
    t = cfg['text']
    img = render_text(t, text, t['size'])
    if img.width > max_w:
        img = render_text(t, text, max(18, int(t['size'] * max_w / img.width) - 1))
    return img


def even(n):
    return n if n % 2 == 0 else n - 1


def compose_sticker(cfg, char_rgba, text):
    W, H = STICKER_W, STICKER_H
    inner_w, inner_h = W - MARGIN * 2, H - MARGIN * 2
    # ขอบขาวคิดจากขนาดรูปจริง เพื่อให้หลังย่อเหลือราว outline_px พิกเซล
    ch = add_outline(char_rgba, max(2, round(cfg['outline_px'] * max(char_rgba.size) / 280)) if cfg['outline_px'] > 0 else 0)
    canvas = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    if text:
        tl = text_layer(cfg, text, inner_w)
        overlap = 14 if cfg['text']['stroke'] > 0 else -4  # มีขอบขาว: ทับขาเล็กน้อย / ไม่มีขอบ: เว้นช่องให้อ่านง่าย
        ch = fit(ch, inner_w, inner_h - tl.height + overlap)
        y0 = MARGIN + max(0, (inner_h - (ch.height + tl.height - overlap)) // 2)
        canvas.alpha_composite(ch, ((W - ch.width) // 2, y0))
        canvas.alpha_composite(tl, ((W - tl.width) // 2, min(H - MARGIN - tl.height, y0 + ch.height - overlap)))
    else:
        ch = fit(ch, inner_w, inner_h)
        canvas.alpha_composite(ch, ((W - ch.width) // 2, (H - ch.height) // 2))
    box = canvas.getbbox()
    if box:  # ตัดขอบใสส่วนเกิน แต่เหลือระยะ MARGIN และให้ขนาดเป็นเลขคู่
        l, t, r, b = max(0, box[0] - MARGIN), max(0, box[1] - MARGIN), min(W, box[2] + MARGIN), min(H, box[3] + MARGIN)
        canvas = canvas.crop((l, t, l + even(r - l), t + even(b - t)))
    return canvas


def icon(cfg, char_rgba, size, margin):
    ch = add_outline(char_rgba, max(2, round(cfg['outline_px'] * 0.6 * max(char_rgba.size) / max(size))) if cfg['outline_px'] > 0 else 0)
    ch = fit(ch, size[0] - margin * 2, size[1] - margin * 2)
    c = Image.new('RGBA', size, (0, 0, 0, 0))
    c.alpha_composite(ch, ((size[0] - ch.width) // 2, (size[1] - ch.height) // 2))
    return c


def preview_sheet(paths, dst, cols=4):
    cell_w, cell_h = STICKER_W + 10, STICKER_H + 10
    rows = (len(paths) + cols - 1) // cols
    sheet = Image.new('RGB', (cols * cell_w, rows * cell_h), (236, 240, 245))
    for i, p in enumerate(paths):
        im = Image.open(p).convert('RGBA')
        x, y = (i % cols) * cell_w + 5, (i // cols) * cell_h + 5
        sheet.paste(im, (x + (STICKER_W - im.width) // 2, y + (STICKER_H - im.height) // 2), im)
    sheet.save(dst)


def finish_set(cfg, folder, items):
    """จากรูปดิบใน raw/ ทำเป็นไฟล์ LINE ใน line/ พร้อม zip และภาพรวม"""
    raw, line = os.path.join(folder, 'raw'), os.path.join(folder, 'line')
    os.makedirs(line, exist_ok=True)
    t = cfg['text']
    if t.get('same_size'):  # ข้อความทุกภาพขนาดเท่ากัน: ย่อตามข้อความที่ยาวที่สุด
        max_w = STICKER_W - MARGIN * 2
        widest = max(render_text(t, it['text'], t['size']).width for it in items if it.get('text'))
        if widest > max_w:
            cfg = {**cfg, 'text': {**t, 'size': max(18, int(t['size'] * max_w / widest) - 1)}}
        log(f"ข้อความทุกภาพใช้ขนาด {cfg['text']['size']}")
    done, chars = [], {}
    for i, it in enumerate(items, 1):
        src = os.path.join(raw, f'{i:02d}.png')
        if not os.path.exists(src):
            continue
        ch = cutout(Image.open(src), cfg.get('key', 'green'))
        chars[i] = ch
        st = compose_sticker(cfg, ch, it.get('text', ''))
        dst = os.path.join(line, f'{i:02d}.png')
        st.save(dst, optimize=True)
        done.append(dst)
    if not done:
        return
    first = chars[min(chars)]
    icon(cfg, first, MAIN_SIZE, 10).save(os.path.join(line, 'main.png'), optimize=True)
    icon(cfg, first, TAB_SIZE, 4).save(os.path.join(line, 'tab.png'), optimize=True)
    with zipfile.ZipFile(os.path.join(folder, 'line_stickers.zip'), 'w', zipfile.ZIP_DEFLATED) as z:
        for f in sorted(os.listdir(line)):
            z.write(os.path.join(line, f), f)
    preview_sheet(done, os.path.join(folder, 'preview.png'))
    big = [f for f in os.listdir(line) if os.path.getsize(os.path.join(line, f)) > 1_000_000]
    log(f'ทำไฟล์ LINE แล้ว {len(done)} ภาพ + main + tab -> {folder}' + (f' (ไฟล์เกิน 1MB: {big})' if big else ''))


# ---------- คำสั่ง ----------

def new_folder(kind):
    d = os.path.join(HERE, 'out', f'{datetime.datetime.now():%Y%m%d-%H%M}-{kind}')
    os.makedirs(os.path.join(d, 'raw'), exist_ok=True)
    return d


def cmd_mascot(cfg, args):
    folder = new_folder('mascot')
    m, n = cfg['model'], args.count
    prompt = cfg['mascot_prompt'] + ' ' + cfg['style_suffix']
    seed = args.seed if args.seed is not None else random.randint(1, 2**31)
    with GpuForImages():
        outs = [os.path.join(folder, 'raw', f'mascot_{i + 1}.png') for i in range(n)]
        sec = run_graph(graph_t2i(m, prompt, seed, n), outs)
        log(f'วาดมาสคอต {n} แบบ ใช้เวลา {sec:.0f} วินาที (seed {seed})')
    # ภาพตัวอย่างแบบตัดพื้นแล้ว เรียงให้เลือก
    previews = []
    for p in outs:
        c = compose_sticker(cfg, cutout(Image.open(p), cfg.get('key', 'green')), os.path.basename(p)[7:-4])
        q = p.replace('.png', '_cut.png')
        c.save(q)
        previews.append(q)
    preview_sheet(previews, os.path.join(folder, 'preview.png'))
    log(f'เลือกมาสคอตจาก {folder}\\preview.png แล้วสั่ง: ai stickers set "{outs[0]}"')


def cmd_set(cfg, args):
    if not args.mascot or not os.path.exists(args.mascot):
        sys.exit('ระบุไฟล์มาสคอตที่มีอยู่จริง เช่น  ai stickers set C:\\ai\\stickers\\out\\...\\raw\\mascot_2.png')
    items = cfg['stickers']
    only = {int(x) for x in args.only.split(',')} if args.only else None
    folder = args.into or new_folder('set')
    os.makedirs(os.path.join(folder, 'raw'), exist_ok=True)
    shutil.copy(args.mascot, os.path.join(folder, 'mascot.png'))
    json.dump(cfg, open(os.path.join(folder, 'config_used.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    m = cfg['model']
    seed0 = args.seed if args.seed is not None else random.randint(1, 2**31)
    with GpuForImages():
        name = upload_image(args.mascot)
        for i, it in enumerate(items, 1):
            if only and i not in only:
                continue
            prompt = cfg['edit_prompt'].replace('{pose}', it['pose']) + ' ' + cfg['style_suffix']
            sec = run_graph(graph_edit(m, name, prompt, seed0 + i), [os.path.join(folder, 'raw', f'{i:02d}.png')])
            log(f'ภาพ {i}/{len(items)} "{it.get("text", "")}" {sec:.0f} วินาที')
    finish_set(cfg, folder, items)


def cmd_edit(cfg, args):
    """แก้รูปตามคำสั่ง (เช่น เปลี่ยนตัวหนังสือบนตัวมาสคอต) ได้ --count แบบให้เลือก"""
    if not args.mascot or not os.path.exists(args.mascot) or not args.prompt:
        sys.exit('ใช้แบบนี้:  ai stickers edit <รูป> --prompt "คำสั่งแก้ภาษาอังกฤษ"')
    folder = new_folder('edit')
    shutil.copy(args.mascot, os.path.join(folder, 'source' + os.path.splitext(args.mascot)[1]))
    seed0 = args.seed if args.seed is not None else random.randint(1, 2**31)
    outs = []
    with GpuForImages():
        name = upload_image(args.mascot)
        for i in range(args.count):
            dst = os.path.join(folder, 'raw', f'edit_{i + 1}.png')
            sec = run_graph(graph_edit(cfg['model'], name, args.prompt, seed0 + i), [dst])
            outs.append(dst)
            log(f'แก้รูปแบบที่ {i + 1}/{args.count} ใช้เวลา {sec:.0f} วินาที')
    log(f'ได้ {len(outs)} แบบที่ {folder}\\raw')


def cmd_text(cfg, args):
    folder = args.mascot  # ใช้ช่องเดียวกันรับโฟลเดอร์
    used = os.path.join(folder, 'config_used.json')
    items = cfg['stickers']
    if not os.path.exists(os.path.join(folder, 'raw')):
        sys.exit('ไม่พบโฟลเดอร์ raw ในชุดนี้')
    if os.path.exists(used) and len(json.load(open(used, encoding='utf-8'))['stickers']) != len(items):
        log('จำนวนสติ๊กเกอร์ใน stickers.json ไม่เท่ากับชุดเดิม จะใส่ข้อความตามลำดับเท่าที่มี')
    finish_set(cfg, folder, items)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('command', choices=['mascot', 'set', 'text', 'edit'])
    ap.add_argument('mascot', nargs='?')
    ap.add_argument('--config', default=os.path.join(HERE, 'stickers.json'))
    ap.add_argument('--count', type=int, default=4)
    ap.add_argument('--only')
    ap.add_argument('--prompt', help='คำสั่งแก้รูปสำหรับ edit')
    ap.add_argument('--into', help='เขียนทับลงโฟลเดอร์ชุดเดิม (ใช้กับ --only เพื่อวาดใหม่บางภาพ)')
    ap.add_argument('--seed', type=int)
    ap.add_argument('--now', action='store_true', help='ไม่ต้องรอช่วงว่างของ routine')
    args = ap.parse_args()
    cfg = json.load(open(args.config, encoding='utf-8'))
    log(f'เริ่ม {args.command}')
    if args.command != 'text' and not args.now:
        wait_for_gap(cfg)
    {'mascot': cmd_mascot, 'set': cmd_set, 'text': cmd_text, 'edit': cmd_edit}[args.command](cfg, args)


if __name__ == '__main__':
    main()
