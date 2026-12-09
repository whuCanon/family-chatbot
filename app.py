import os
import time
import json
import glob
import uuid
import base64
import shutil
import queue
import threading
import concurrent.futures
import requests
from flask import Flask, request, jsonify, send_from_directory, session, Response, stream_with_context
from dotenv import load_dotenv
from PIL import Image
import pillow_heif

# 注册 HEIF 格式支持，使 Pillow 能够打开 HEIC/HEIF 图片
pillow_heif.register_heif_opener()

load_dotenv()

app = Flask(__name__, static_folder='static')
app.secret_key = os.getenv("FLASK_SECRET_KEY", "complex_fixed_secret_key_for_persistence")
app.config['PERMANENT_SESSION_LIFETIME'] = 3600 * 24 * 30 
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 全局 API 请求最大限制 50MB

# --- Configuration ---
SITE_PASSWORD = os.getenv("SITE_PASSWORD", "lwtlwt123")

# Gemini Config
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_NATIVE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent"

# Model Parameters
DEFAULT_SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", "You are a helpful and friendly family AI assistant.")
try:
    MAX_OUTPUT_TOKENS = int(os.getenv("MAX_OUTPUT_TOKENS", "8192"))
except:
    MAX_OUTPUT_TOKENS = 8192

# 文本模型（Gemini 4 Flash / Pro）支持的思考强度
THINKING_LEVELS = ["low", "medium", "high", "xhigh"]
DEFAULT_THINKING_LEVEL = os.getenv("THINKING_LEVEL", "medium").lower()
if DEFAULT_THINKING_LEVEL not in THINKING_LEVELS:
    DEFAULT_THINKING_LEVEL = "medium"

# 文本模型别名映射（含已下线模型，历史对话统一映射到当前可用模型）
TEXT_MODEL_ALIASES = {
    "gemini-4": "gemini-4-neon",
    "gemini-4.0": "gemini-4-neon",
    "gemini-4-pro": "gemini-4-neon",
    "gemini-4-argon": "gemini-4-neon",
    "gemini-3.1-pro-preview": "gemini-4-neon",
    "gemini-4-flash": "gemini-4-hydrogen",
    "gemini-3.6-flash": "gemini-4-hydrogen",  # Gemini 3.6 Flash 已移除，映射为 Gemini 4 Flash
}
SUPPORTED_TEXT_MODELS = ["gemini-4-hydrogen", "gemini-4-neon"]

# 生图模型别名映射
IMAGE_MODEL_ALIASES = {
    "nano-banana-3": "gemini-nano-banana-3",
    "nano-banana-2.1": "gemini-nano-banana-2.1",
    "nano-banana-2": "gemini-3.1-flash-image",
    "gemini-3-pro-image-preview": "gemini-3.1-flash-image",
}
SUPPORTED_IMAGE_MODELS = ["gemini-nano-banana-3", "gemini-nano-banana-2.1", "gemini-3.1-flash-image"]

IMAGE_CACHE_DIR = "logs/cache_images"
if not os.path.exists(IMAGE_CACHE_DIR):
    os.makedirs(IMAGE_CACHE_DIR)

MAX_IMAGE_GENERATION_COUNT = 4
try:
    DEFAULT_IMAGE_COUNT = int(os.getenv("IMAGE_GENERATION_COUNT", "1"))
except (TypeError, ValueError):
    DEFAULT_IMAGE_COUNT = 1
DEFAULT_IMAGE_COUNT = max(1, min(MAX_IMAGE_GENERATION_COUNT, DEFAULT_IMAGE_COUNT))
_cleanup_lock = threading.Lock()

# --- Security & Blacklist System ---
SECURITY_FILE = "logs/security.json"
MAX_LOGIN_ATTEMPTS = 3

def load_security_data():
    """加载安全数据"""
    if not os.path.exists(SECURITY_FILE):
        return {"blacklist": [], "attempts": {}}
    try:
        with open(SECURITY_FILE, 'r') as f:
            return json.load(f)
    except:
        return {"blacklist": [], "attempts": {}}

def save_security_data(data):
    """保存安全数据"""
    try:
        with open(SECURITY_FILE, 'w') as f:
            json.dump(data, f, indent=4)
    except Exception as e:
        print(f"Failed to save security data: {e}")

def get_client_ip():
    """获取客户端真实IP"""
    if request.headers.getlist("X-Forwarded-For"):
        return request.headers.getlist("X-Forwarded-For")[0]
    return request.remote_addr

def cleanup_old_images():
    """清理旧文件/签名，保留最新的500张/个"""
    with _cleanup_lock:
        try:
            files = glob.glob(os.path.join(IMAGE_CACHE_DIR, "*"))
            if len(files) <= 1000:
                return
            files.sort(key=os.path.getctime)
            files_to_delete = files[:len(files) - 500]
            for f in files_to_delete:
                try:
                    os.remove(f)
                except FileNotFoundError:
                    pass
                except Exception as e:
                    print(f"Error deleting old cached file {f}: {e}")
        except Exception as e:
            print(f"Cleanup failed: {e}")

def has_transparency(img):
    """判断图片是否含有透明像素（RGBA/LA/调色板透明色）"""
    if img.mode in ("RGBA", "LA", "PA"):
        try:
            alpha = img.getchannel("A")
            return alpha.getextrema()[0] < 255
        except Exception:
            return True
    if img.mode == "P":
        return "transparency" in img.info
    return False

def process_and_save_file(file):
    """保存上传的文件（图片或PDF），严格检查最大10MB限制"""
    cleanup_old_images()

    # 校验文件大小 (10MB Max per file)
    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(0)
    
    MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
    if size > MAX_FILE_SIZE:
        raise ValueError(f"File '{file.filename}' exceeds 10MB size limit (文件大小不能超过10MB)")

    original_filename = file.filename or "file.dat"
    original_ext = os.path.splitext(original_filename)[1].lower()
    
    # 检查是否为 PDF 文档
    if original_ext == '.pdf' or file.mimetype == 'application/pdf':
        filename = f"{uuid.uuid4()}.pdf"
        filepath = os.path.join(IMAGE_CACHE_DIR, filename)
        file.save(filepath)
        print(f"[Upload PDF] Saved PDF: {filepath}, size: {size} bytes")
        return filename, 'pdf', original_filename

    # 检查是否为文本文件
    TEXT_EXTENSIONS = ['.txt', '.json', '.md', '.csv', '.log', '.xml', '.yaml', '.yml', '.py', '.js', '.html', '.css', '.sh', '.sql', '.conf', '.ini', '.toml']
    TEXT_MIMETYPES = ['text/', 'application/json', 'application/xml', 'application/x-yaml']
    is_text = original_ext in TEXT_EXTENSIONS or any(file.mimetype and file.mimetype.startswith(m) for m in TEXT_MIMETYPES)
    if is_text:
        filename = f"{uuid.uuid4()}{original_ext}"
        filepath = os.path.join(IMAGE_CACHE_DIR, filename)
        file.save(filepath)
        print(f"[Upload Text] Saved text file: {filepath}, size: {size} bytes")
        return filename, 'text', original_filename

    # 图片处理逻辑
    is_heic = original_ext in ['.heic', '.heif']
    if is_heic:
        ext = '.jpg'
    elif original_ext in ['.jpg', '.jpeg', '.png', '.webp', '.gif']:
        ext = original_ext
    else:
        ext = '.jpg'

    filename = f"{uuid.uuid4()}{ext}"
    filepath = os.path.join(IMAGE_CACHE_DIR, filename)
    temp_filepath = os.path.join(IMAGE_CACHE_DIR, f"temp_{uuid.uuid4()}{original_ext}")
    file.save(temp_filepath)

    try:
        with Image.open(temp_filepath) as img:
            file_size = os.path.getsize(temp_filepath)
            width, height = img.size
            needs_resize = file_size > 5 * 1024 * 1024 or (width * height) > 1e7
            needs_conversion = is_heic or (original_ext not in ['.jpg', '.jpeg', '.png', '.webp', '.gif'])

            if needs_conversion or needs_resize:
                if needs_resize:
                    img.thumbnail((1920, 1920))
                if has_transparency(img):
                    # 含透明通道（PNG/WebP/HEIC 等）：转存为 RGBA PNG，避免透明区域被填成黑/白底
                    if img.mode != "RGBA":
                        img = img.convert("RGBA")
                    filename = f"{os.path.splitext(filename)[0]}.png"
                    filepath = os.path.join(IMAGE_CACHE_DIR, filename)
                    img.save(filepath, "PNG", optimize=True)
                else:
                    if img.mode not in ("RGB",):
                        img = img.convert("RGB")
                    filename = f"{os.path.splitext(filename)[0]}.jpg"
                    filepath = os.path.join(IMAGE_CACHE_DIR, filename)
                    img.save(filepath, "JPEG", quality=85)
            else:
                shutil.move(temp_filepath, filepath)
                temp_filepath = None
    except Exception as e:
        if temp_filepath and os.path.exists(temp_filepath):
            try: os.remove(temp_filepath)
            except: pass
        raise Exception(f"Failed to process image: {str(e)}")
    finally:
        if temp_filepath and os.path.exists(temp_filepath):
            try: os.remove(temp_filepath)
            except: pass

    return filename, 'image', original_filename

def encode_image_from_path(image_path):
    """读取本地图片并转换为Base64，供LLM API调用"""
    try:
        with open(image_path, "rb") as image_file:
            return base64.b64encode(image_file.read()).decode('utf-8')
    except:
        return None

# Gemini Files API 缓存管理
GEMINI_FILE_CACHE = {}

def get_gemini_file_uri(local_filename, original_name=None):
    """
    通过 Google Gemini Files API 上传本地 PDF 文件并返回 fileUri
    参考: https://ai.google.dev/gemini-api/docs/document-processing#python_2
    """
    cached = GEMINI_FILE_CACHE.get(local_filename)
    if cached and (time.time() - cached.get("timestamp", 0) < 3600 * 24):
        return cached["uri"]

    local_path = os.path.join(IMAGE_CACHE_DIR, local_filename)
    if not os.path.exists(local_path):
        raise FileNotFoundError(f"Local cached file {local_filename} not found")

    display_name = original_name or local_filename
    print(f"[Gemini Files API] Uploading local PDF {local_path} ({os.path.getsize(local_path)} bytes)...")

    init_url = f"https://generativelanguage.googleapis.com/upload/v1beta/files?key={GEMINI_API_KEY}"
    file_size = os.path.getsize(local_path)
    headers = {
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(file_size),
        "X-Goog-Upload-Header-Content-Type": "application/pdf",
        "Content-Type": "application/json"
    }
    file_metadata = {"file": {"display_name": display_name}}

    resp = requests.post(init_url, headers=headers, json=file_metadata, timeout=30)
    resp.raise_for_status()
    upload_url = resp.headers.get("X-Goog-Upload-URL")

    with open(local_path, "rb") as f:
        file_bytes = f.read()

    upload_headers = {
        "X-Goog-Upload-Offset": "0",
        "X-Goog-Upload-Command": "upload, finalize",
        "Content-Type": "application/pdf"
    }
    up_resp = requests.post(upload_url, headers=upload_headers, data=file_bytes, timeout=60)
    up_resp.raise_for_status()

    res_json = up_resp.json()
    file_info = res_json.get("file", {})
    file_uri = file_info.get("uri")
    print(f"[Gemini Files API] Successfully uploaded PDF. URI: {file_uri}")

    GEMINI_FILE_CACHE[local_filename] = {
        "uri": file_uri,
        "name": file_info.get("name"),
        "timestamp": time.time()
    }
    return file_uri

# --- Routes ---

@app.route('/')
def index():
    return send_from_directory('static', 'index.html')

@app.route('/assets/<path:filename>')
def serve_assets(filename):
    """提供assets目录的静态文件访问"""
    return send_from_directory('assets', filename)

@app.route('/<path:path>')
def serve_static(path):
    return send_from_directory('static', path)

@app.route('/api/auth/login', methods=['POST'])
def login():
    client_ip = get_client_ip()
    security_data = load_security_data()
    
    if client_ip in security_data.get("blacklist", []):
        time.sleep(1) 
        return jsonify({"success": False, "error": "Access denied. IP banned."}), 403

    data = request.json
    if not data or 'password' not in data:
        return jsonify({"success": False, "error": "Invalid request"}), 400

    password = str(data.get('password', ''))
    if len(password) > 100:
        return jsonify({"success": False, "error": "Input too long"}), 400

    if password == SITE_PASSWORD:
        if client_ip in security_data["attempts"]:
            del security_data["attempts"][client_ip]
            save_security_data(security_data)
        session['authenticated'] = True
        session.permanent = True
        return jsonify({"success": True})
    else:
        attempts = security_data["attempts"].get(client_ip, 0) + 1
        security_data["attempts"][client_ip] = attempts
        if attempts >= MAX_LOGIN_ATTEMPTS:
            if client_ip not in security_data["blacklist"]:
                security_data["blacklist"].append(client_ip)
            if client_ip in security_data["attempts"]:
                del security_data["attempts"][client_ip]
            save_security_data(security_data)
            return jsonify({"success": False, "error": "Too many failed attempts. Banned."}), 403
        else:
            save_security_data(security_data)
            return jsonify({"success": False, "error": "Incorrect password."}), 401

@app.route('/api/auth/check', methods=['GET'])
def check_auth():
    return jsonify({"authenticated": session.get('authenticated', False)})

def check_session():
    if not session.get('authenticated'):
        return False
    return True

@app.route('/images/cache/<path:filename>')
def serve_cached_image(filename):
    """提供图片及PDF文件访问"""
    if filename.endswith('.pdf'):
        return send_from_directory(IMAGE_CACHE_DIR, filename, mimetype='application/pdf')
    return send_from_directory(IMAGE_CACHE_DIR, filename)

@app.route('/api/upload', methods=['POST'])
def upload_file_route():
    """处理图片和PDF文档上传，单文件限制10MB"""
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401

    if 'file' not in request.files:
        return jsonify({"error": "No file part"}), 400
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({"error": "No selected file"}), 400

    try:
        filename, file_type, original_name = process_and_save_file(file)
        url = f"/images/cache/{filename}"
        return jsonify({
            "url": url,
            "name": original_name,
            "file_type": file_type,
            "is_pdf": file_type == 'pdf'
        })
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# --- Chat & Gemini Logic ---

def convert_openai_to_gemini(messages):
    """转换前端消息列表为 Google Gemini 原生 contents 结构"""
    gemini_contents = []
    for msg in messages:
        role = msg.get('role')
        content = msg.get('content', '')
        
        if role == 'assistant': gemini_role = 'model'
        elif role == 'user': gemini_role = 'user'
        else: continue 

        parts = []
        if isinstance(content, str):
            parts.append({"text": content})
        elif isinstance(content, list):
            for item in content:
                item_type = item.get("type")
                if item_type == "text":
                    parts.append({"text": item.get("text", "")})
                elif item_type == "image_url":
                    image_url_obj = item.get("image_url", {})
                    url = image_url_obj.get("url", "")

                    if url.startswith("/images/cache/"):
                        filename = url.split("/")[-1]
                        local_path = os.path.join(IMAGE_CACHE_DIR, filename)
                        
                        # 处理 PDF 文档
                        if filename.lower().endswith(".pdf"):
                            try:
                                original_name = item.get("name") or filename
                                file_uri = get_gemini_file_uri(filename, original_name)
                                parts.append({
                                    "fileData": {
                                        "mimeType": "application/pdf",
                                        "fileUri": file_uri
                                    }
                                })
                            except Exception as e:
                                print(f"[Gemini] PDF process error: {e}")
                        else:
                            # 图片 base64 inlineData
                            base64_str = encode_image_from_path(local_path)
                            if base64_str:
                                mime_type = "image/jpeg"
                                lower_name = filename.lower()
                                if lower_name.endswith('.png'): mime_type = "image/png"
                                elif lower_name.endswith('.webp'): mime_type = "image/webp"
                                elif lower_name.endswith('.gif'): mime_type = "image/gif"
                                parts.append({
                                    "inlineData": {
                                        "mimeType": mime_type,
                                        "data": base64_str
                                    }
                                })
                    elif url.startswith("data:"):
                        try:
                            header, base64_data = url.split(",", 1)
                            mime_type = header.split(":")[1].split(";")[0]
                            parts.append({
                                "inlineData": {
                                    "mimeType": mime_type,
                                    "data": base64_data
                                }
                            })
                        except: pass

                elif item_type == "file_url":
                    file_url_obj = item.get("file_url", {})
                    url = file_url_obj.get("url", "") or item.get("url", "")
                    if url.startswith("/images/cache/"):
                        filename = url.split("/")[-1]
                        original_name = file_url_obj.get("name") or item.get("name") or filename
                        file_type = item.get("file_type") or file_url_obj.get("file_type", "")
                        local_path = os.path.join(IMAGE_CACHE_DIR, filename)

                        # 文本文件：直接读取内容作为 text part
                        if file_type == 'text' or not filename.lower().endswith('.pdf'):
                            try:
                                with open(local_path, 'r', encoding='utf-8') as f:
                                    text_content = f.read()
                                parts.append({"text": f"📎 File: {original_name}\n```\n{text_content}\n```"})
                            except Exception as e:
                                print(f"[Gemini] Text file read error: {e}")
                        else:
                            # PDF 文档：通过 Gemini Files API 上传
                            try:
                                file_uri = get_gemini_file_uri(filename, original_name)
                                parts.append({
                                    "fileData": {
                                        "mimeType": "application/pdf",
                                        "fileUri": file_uri
                                    }
                                })
                            except Exception as e:
                                print(f"[Gemini] PDF process error: {e}")

                if 'thoughtSignature' in item:
                    if parts:
                        thought_sig = item.get('thoughtSignature')
                        # 前端保存的是 .sig 文件的 URL，需要读取文件内容作为真实签名
                        if isinstance(thought_sig, str) and thought_sig.startswith("/images/cache/"):
                            sig_path = os.path.join(IMAGE_CACHE_DIR, os.path.basename(thought_sig))
                            try:
                                with open(sig_path, 'r') as f:
                                    thought_sig = f.read().strip()
                            except Exception as e:
                                print(f"[Gemini] Thought signature read error: {e}")
                                thought_sig = None
                        if thought_sig:
                            parts[-1]['thoughtSignature'] = thought_sig
        
        if parts:
            gemini_contents.append({"role": gemini_role, "parts": parts})
    return gemini_contents

def extract_thought_title(text):
    """从思考摘要中提取标题（通常是首行的 **加粗标题**），否则取首行截断"""
    if not text:
        return ""
    first = text.strip().split('\n', 1)[0].strip().strip('*').strip()
    return first[:80]

def normalize_text_model(model_name):
    """将别名/已下线模型映射为当前支持的文本模型，未知模型回退到 Gemini 4 Flash"""
    model_name = TEXT_MODEL_ALIASES.get(model_name, model_name)
    if model_name not in SUPPORTED_TEXT_MODELS:
        model_name = "gemini-4-hydrogen"
    return model_name

def normalize_thinking_level(level):
    level = str(level or "").strip().lower()
    return level if level in THINKING_LEVELS else DEFAULT_THINKING_LEVEL

def stream_gemini_native(model_name, messages, web_search=False, thinking_level=None):
    """使用 Google Gemini 原生 API 进行流式生成，支持网络搜索 Grounding 与思考强度"""
    model_name = normalize_text_model(model_name)
    thinking_level = normalize_thinking_level(thinking_level)

    # alt=sse：按 SSE 逐块返回，每块是一行完整 JSON，便于实时转发
    target_url = GEMINI_NATIVE_URL.format(model=model_name) + f"?alt=sse&key={GEMINI_API_KEY}"
    print(f"[Gemini Native] Generating content with model: {model_name}, thinking_level: {thinking_level}, web_search: {web_search}")
    headers = {"Content-Type": "application/json"}
    contents = convert_openai_to_gemini(messages)

    generation_config = {
        "maxOutputTokens": MAX_OUTPUT_TOKENS,
        # includeThoughts：返回思考摘要，用于在等待期间给前端展示进度
        "thinkingConfig": {
            "includeThoughts": True,
            "thinkingLevel": thinking_level.upper()
        }
    }

    payload = {
        "contents": contents,
        "system_instruction": {"parts": [{"text": DEFAULT_SYSTEM_PROMPT}]},
        "generationConfig": generation_config
    }

    if web_search:
        payload["tools"] = [{"google_search": {}}]

    try:
        # (连接超时, 读取超时)：Pro 模型 + 联网搜索在首个 token 前可能思考较久
        with requests.post(target_url, json=payload, headers=headers, stream=True, timeout=(10, 300)) as resp:
            if resp.status_code != 200:
                error_msg = f"Gemini API Error ({resp.status_code}): {resp.text}"
                print(error_msg)
                yield f"data: {json.dumps({'error': error_msg})}\n\n"
                return

            grounding_meta = None
            searching_notified = False
            for line in resp.iter_lines(chunk_size=None):
                if not line: continue
                decoded_line = line.decode('utf-8').strip()
                if not decoded_line.startswith('data:'):
                    continue

                try:
                    chunk_json = json.loads(decoded_line[5:])
                    candidates = chunk_json.get('candidates', [])
                    if candidates:
                        cand = candidates[0]
                        if cand.get('groundingMetadata'):
                            grounding_meta = cand.get('groundingMetadata')
                            if not searching_notified and grounding_meta.get('webSearchQueries'):
                                searching_notified = True
                                q_text = "、".join(grounding_meta['webSearchQueries'][:3])
                                yield f"data: {json.dumps({'status': f'已搜索：{q_text}'}, ensure_ascii=False)}\n\n"
                        parts = cand.get('content', {}).get('parts', [])
                        text_chunk = ""
                        for part in parts:
                            if part.get('thought'):
                                summary = extract_thought_title(part.get('text', ''))
                                if summary:
                                    yield f"data: {json.dumps({'status': summary}, ensure_ascii=False)}\n\n"
                                continue
                            if 'text' in part: text_chunk += part['text']
                        if text_chunk:
                            openai_chunk = {
                                "id": "chatcmpl-gemini",
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": model_name,
                                "choices": [{"index": 0, "delta": {"content": text_chunk}, "finish_reason": None}]
                            }
                            yield f"data: {json.dumps(openai_chunk)}\n\n"
                except json.JSONDecodeError:
                    continue
                except Exception as e:
                    print(f"Gemini Parse Error: {e}")

            if web_search and grounding_meta:
                sources = []
                seen_uris = set()
                for chunk in grounding_meta.get('groundingChunks', []):
                    web = chunk.get('web', {})
                    uri = web.get('uri')
                    title = web.get('title') or uri
                    if uri and uri not in seen_uris:
                        seen_uris.add(uri)
                        sources.append(f"[{title}]({uri})")
                
                if sources:
                    sources_md = "\n\n---\n**🔍 搜索来源：**\n" + "\n".join([f"- {s}" for s in sources[:5]])
                    openai_chunk = {
                        "id": "chatcmpl-gemini",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model_name,
                        "choices": [{"index": 0, "delta": {"content": sources_md}, "finish_reason": None}]
                    }
                    yield f"data: {json.dumps(openai_chunk)}\n\n"

            yield "data: [DONE]\n\n"
    except Exception as e:
        yield f"data: {json.dumps({'error': str(e)})}\n\n"

@app.route('/api/chat/generate-title', methods=['POST'])
def generate_title():
    """基于用户首条消息生成对话标题"""
    if not check_session(): 
        return jsonify({"error": "Unauthorized"}), 401
    
    data = request.json
    first_message = data.get('message', '')
    
    if not first_message:
        return jsonify({"title": "New Chat"})
    
    if len(first_message) > 500:
        first_message = first_message[:500] + "..."
    
    title_prompt = f"""Based on the following user message, generate a short and concise title in Chinese that summarizes the topic. 
Only respond with the title itself, no quotes, no explanation, no punctuation at the end.

User message: {first_message}

Title:"""
    
    model_name = "gemini-3.5-flash-lite"
    target_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
    headers = {"Content-Type": "application/json"}
    
    payload = {
        "contents": [{"parts": [{"text": title_prompt}]}],
        "generationConfig": {
            "temperature": 1.0,
            "maxOutputTokens": 50,
        }
    }
    
    try:
        resp = requests.post(target_url, json=payload, headers=headers, timeout=10)
        if resp.status_code != 200 or resp.json() == []:
            print(f"Title generation error: {resp.text}")
            return jsonify({"title": "New Chat"})

        resp_json = resp.json()
        candidates = resp_json.get('candidates', [])
        if not candidates:
            return jsonify({"title": "New Chat"})
        
        parts = candidates[0].get('content', {}).get('parts', [])
        if parts and 'text' in parts[0]:
            title = parts[0]['text'].strip().strip('"\'')
            if len(title) > 50:
                title = title[:47] + "..."
            return jsonify({"title": title if title else "New Chat"})
        
        return jsonify({"title": "New Chat"})
    except Exception as e:
        print(f"Title generation failed: {e}")
        return jsonify({"title": "New Chat"})

@app.route('/api/chat/completions', methods=['POST'])
def chat_proxy():
    """统一的对话 API 接口，全面基于 Google Gemini 原生 API"""
    if not check_session(): return jsonify({"error": "Unauthorized"}), 401
    
    data = request.json
    model = data.get('model') or 'gemini-4-hydrogen'
    raw_messages = data.get('messages', [])
    web_search = data.get('web_search', False) or data.get('enable_search', False) or data.get('search', False)
    thinking_level = data.get('thinking_level') or data.get('thinkingLevel')
    
    MAX_HISTORY = 50
    if len(raw_messages) > MAX_HISTORY:
        raw_messages = raw_messages[-MAX_HISTORY:]

    resp = Response(
        stream_with_context(with_keepalive(stream_gemini_native(model, raw_messages, web_search=web_search, thinking_level=thinking_level))),
        content_type='text/event-stream'
    )
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['X-Accel-Buffering'] = 'no'  # 让 nginx 不缓冲流式输出
    return resp

KEEPALIVE_INTERVAL = 15  # 秒

def with_keepalive(gen, interval=KEEPALIVE_INTERVAL):
    """在后台线程消费上游生成器；立即发送一条 SSE 注释以尽快发出响应头，
    并在上游长时间无输出（如模型思考/搜索）时定期发送保活注释，避免反向代理超时。"""
    q = queue.Queue()
    stop = threading.Event()
    _END = object()

    def worker():
        try:
            for item in gen:
                if stop.is_set():
                    break
                q.put(item)
        except Exception as e:
            q.put(f"data: {json.dumps({'error': str(e)})}\n\n")
        finally:
            try:
                gen.close()
            except Exception:
                pass
            q.put(_END)

    threading.Thread(target=worker, daemon=True).start()
    try:
        yield ": connected\n\n"
        while True:
            try:
                item = q.get(timeout=interval)
            except queue.Empty:
                yield ": keepalive\n\n"
                continue
            if item is _END:
                break
            yield item
    finally:
        # 客户端断开时通知后台线程尽快停止
        stop.set()

def _save_generated_image_part(part):
    """将 Gemini 返回的图片 part 落盘缓存并返回 URL 与 thoughtSignature URL"""
    image_data_obj = part.get('inlineData') or part.get('inline_data') or {}
    raw_b64 = image_data_obj.get('data')
    if not raw_b64:
        return None

    img_data = base64.b64decode(raw_b64)

    # 按返回的 MIME 类型保存，PNG 保留 Alpha 通道（透明背景）
    result_mime = image_data_obj.get('mimeType') or image_data_obj.get('mime_type') or ''
    file_ext = {"image/png": ".png", "image/webp": ".webp"}.get(result_mime, ".jpg")

    filename = f"{uuid.uuid4()}"
    filepath = os.path.join(IMAGE_CACHE_DIR, f"{filename}{file_ext}")
    with open(filepath, "wb") as f:
        f.write(img_data)

    image_url = f"/images/cache/{filename}{file_ext}"

    raw_thought_signature = part.get('thoughtSignature')
    sig_ext = ".sig"
    sig_path = os.path.join(IMAGE_CACHE_DIR, f"{filename}{sig_ext}")
    with open(sig_path, "w") as f:
        f.write(raw_thought_signature or "")

    sig_url = f"/images/cache/{filename}{sig_ext}"
    return {
        "url": image_url,
        "thoughtSignature": sig_url
    }


def _request_single_image(google_url, payload, allow_multiple_parts=False):
    """请求一次 Gemini 生图接口并落盘保存生成的图片"""
    headers = {"Content-Type": "application/json"}
    try:
        with requests.post(google_url, json=payload, headers=headers, timeout=(10, 180)) as resp:
            if resp.status_code != 200:
                return None, f"Gemini API Error: {resp.text}", resp.status_code

            resp_json = resp.json()

        candidates = resp_json.get('candidates', [])
        if not candidates:
            return None, "Image generation failed.", 500

        parts = candidates[0].get('content', {}).get('parts', [])
        image_parts = [
            part for part in parts
            if not part.get('thought') and ('inlineData' in part or 'inline_data' in part)
        ]
        if not image_parts:
            for part in reversed(parts):
                if 'inlineData' in part or 'inline_data' in part:
                    image_parts = [part]
                    break

        if not image_parts:
            return None, "Model refused or returned no image.", 500

        selected_parts = image_parts if allow_multiple_parts else [image_parts[-1]]
        saved_items = []
        for part in selected_parts:
            item = _save_generated_image_part(part)
            if item:
                saved_items.append(item)

        if not saved_items:
            return None, "Model refused or returned no image.", 500

        return saved_items, None, 200
    except Exception as e:
        return None, str(e), 500


def _stream_image_generations(google_url, payload, count):
    """流式返回单图或多图生成结果（每完成一张立即推送 SSE 事件）"""
    yield f"data: {json.dumps({'type': 'meta', 'count': count}, ensure_ascii=False)}\n\n"

    if count <= 1:
        items, err, _ = _request_single_image(google_url, payload, allow_multiple_parts=True)
        if err:
            yield f"data: {json.dumps({'type': 'error', 'index': 0, 'error': err}, ensure_ascii=False)}\n\n"
        else:
            for idx, item in enumerate(items):
                event = {
                    'type': 'image',
                    'index': idx,
                    'url': item['url'],
                    'thoughtSignature': item['thoughtSignature']
                }
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            cleanup_old_images()
        yield "data: [DONE]\n\n"
        return

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=min(count, MAX_IMAGE_GENERATION_COUNT))
    try:
        future_to_idx = {
            executor.submit(_request_single_image, google_url, payload, False): idx
            for idx in range(count)
        }
        any_saved = False
        for future in concurrent.futures.as_completed(future_to_idx):
            slot_idx = future_to_idx[future]
            try:
                items, err, _ = future.result()
            except Exception as e:
                items, err = None, str(e)

            if err or not items:
                yield f"data: {json.dumps({'type': 'error', 'index': slot_idx, 'error': err or 'Image generation failed.'}, ensure_ascii=False)}\n\n"
            else:
                any_saved = True
                item = items[0]
                event = {
                    'type': 'image',
                    'index': slot_idx,
                    'url': item['url'],
                    'thoughtSignature': item['thoughtSignature']
                }
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

        if any_saved:
            cleanup_old_images()
        yield "data: [DONE]\n\n"
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


@app.route('/api/images/generations', methods=['POST'])
def image_proxy():
    if not check_session(): return jsonify({"error": "Unauthorized"}), 401
    
    req_data = request.json or {}
    messages = req_data.get('messages', [])
    
    if not messages:
        prompt = req_data.get('prompt', '')
        if prompt:
            messages = [{"role": "user", "content": prompt}]
            if req_data.get('image_url'): 
                messages[0]["content"] = [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": req_data.get('image_url')}}
                ]

    gemini_contents = convert_openai_to_gemini(messages)
    
    gemini_model = req_data.get('model') or 'gemini-nano-banana-3'
    gemini_model = IMAGE_MODEL_ALIASES.get(gemini_model, gemini_model)
    if gemini_model not in SUPPORTED_IMAGE_MODELS:
        return jsonify({"error": {"message": f"Unsupported image model: {gemini_model}"}}), 400

    google_url = f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent?key={GEMINI_API_KEY}"
    
    image_size = req_data.get('size', '2K')
    if image_size not in ["1K", "2K", "4K"]:
        image_size = "2K"

    image_config = {"imageSize": image_size}
    aspect_ratio = req_data.get('aspect_ratio') or req_data.get('aspectRatio')
    ALLOWED_ASPECT_RATIOS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9", "5:4", "4:5", "1:4", "4:1", "1:8", "8:1"]
    if aspect_ratio in ALLOWED_ASPECT_RATIOS:
        image_config["aspectRatio"] = aspect_ratio

    raw_count = req_data.get('n', req_data.get('count', DEFAULT_IMAGE_COUNT))
    try:
        count = int(raw_count)
    except (TypeError, ValueError):
        count = DEFAULT_IMAGE_COUNT
    count = max(1, min(MAX_IMAGE_GENERATION_COUNT, count))

    use_stream = bool(req_data.get('stream', False))

    print(f"[Gemini Image] Requesting image generation with model: {gemini_model}, size: {image_size}, aspect_ratio: {image_config.get('aspectRatio', 'auto (model decided)')}, count: {count}, stream: {use_stream}")

    payload = {
        "contents": gemini_contents,
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": image_config
        }
    }

    if use_stream:
        resp = Response(
            stream_with_context(with_keepalive(_stream_image_generations(google_url, payload, count))),
            content_type='text/event-stream'
        )
        resp.headers['Cache-Control'] = 'no-cache'
        resp.headers['X-Accel-Buffering'] = 'no'
        return resp

    if count == 1:
        items, err, status_code = _request_single_image(google_url, payload, allow_multiple_parts=True)
        if err:
            return jsonify({"error": {"message": err}}), status_code
        cleanup_old_images()
        return jsonify({
            "created": int(time.time()),
            "data": items
        })

    results_by_idx = [None] * count
    first_error = None
    first_status = 500
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(count, MAX_IMAGE_GENERATION_COUNT)) as executor:
        future_to_idx = {
            executor.submit(_request_single_image, google_url, payload, False): idx
            for idx in range(count)
        }
        for future in concurrent.futures.as_completed(future_to_idx):
            slot_idx = future_to_idx[future]
            try:
                items, err, status_code = future.result()
            except Exception as e:
                items, err, status_code = None, str(e), 500
            if err or not items:
                if first_error is None:
                    first_error = err or "Image generation failed."
                    first_status = status_code
            else:
                results_by_idx[slot_idx] = items[0]

    results = [item for item in results_by_idx if item is not None]
    if not results:
        return jsonify({"error": {"message": first_error or "Image generation failed."}}), first_status

    cleanup_old_images()
    return jsonify({
        "created": int(time.time()),
        "data": results
    })

if __name__ == '__main__':
    app.run(host='127.0.0.1', port=8080, debug=False)
