from flask import Flask, request, jsonify, render_template, url_for
from flask_cors import CORS
import requests
import logging
import time
from datetime import datetime
import threading
import subprocess
import os
import json
from werkzeug.utils import secure_filename

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler('chat.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)



app = Flask(__name__)
CORS(app)

# 添加控制变量
generation_control = threading.Event()

# 添加聊天记录相关的配置
CHAT_HISTORY_DIR = 'chat_history'  # 聊天记录保存目录
if not os.path.exists(CHAT_HISTORY_DIR):
    os.makedirs(CHAT_HISTORY_DIR)

# ==================== 新增功能配置 ====================
# 上传文件保存目录（访问文件功能）
UPLOAD_FOLDER = 'uploads'
if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER)

# 技能库 JSON 文件（skill 技能功能）
SKILLS_FILE = 'skills.json'

# 定时任务 JSON 文件（定时任务功能）
SCHEDULES_FILE = 'schedules.json'

# 允许上传的文本类文件扩展名（访问文件功能）
ALLOWED_TEXT_EXTENSIONS = {
    'txt', 'md', 'py', 'js', 'mjs', 'cjs', 'ts', 'json', 'html', 'css',
    'csv', 'xml', 'yaml', 'yml', 'ini', 'conf', 'cfg', 'log', 'sh', 'bat',
    'ps1', 'java', 'c', 'cpp', 'h', 'hpp', 'go', 'rs', 'rb', 'php', 'sql',
    'toml', 'vue', 'jsx', 'tsx', 'sass', 'scss', 'less', 'r', 'pl', 'lua'
}

# 上传文件内容读取大小上限（512KB，超出只读前段）
MAX_FILE_READ_SIZE = 512 * 1024

# 待提醒通知队列（内存，定时任务功能）
pending_notifications = []
notifications_lock = threading.Lock()

# 添加 Ollama 路径配置
OLLAMA_PATH = {
    'windows': r"C:\Users\17506\AppData\Local\Programs\Ollama\ollama.exe",  # Windows 默认路径
    'linux': 'ollama',  # Linux/Mac 默认使用 PATH
}

@app.route('/')
def index():
    logger.info("访问主页")
    return render_template('index.html')

@app.route('/stop', methods=['POST'])
def stop_generation():
    try:
        # 发送停止信号
        generation_control.set()
        logger.info("收到停止生成请求")
        
        # 确保 Ollama 服务运行
        if not check_ollama_service():
            if not start_ollama_service():
                raise Exception("无法启动 Ollama 服务")
            logger.info("Ollama 服务已自动启动")
        
        # 获取可用模型列表
        models_response = requests.get('http://localhost:11434/api/tags')
        models = models_response.json()['models']
        default_model = models[0]['name'] if models else 'deepseek-r1:7b'
        
        # 从请求中获取当前选择的模型
        data = request.json
        selected_model = data.get('model', default_model)
        
        # 调用 Ollama API 的停止接口
        response = requests.post('http://localhost:11434/api/stop', 
            json={
                "model": selected_model
            })
        
        return jsonify({
            "status": "success",
            "message": "已停止生成"
        })
    except Exception as e:
        logger.exception("停止生成时发生错误")
        return jsonify({
            "status": "error",
            "message": str(e)
        })

@app.route('/chat', methods=['POST'])
def chat():
    try:
        # 重置停止信号
        generation_control.clear()
        
        start_time = time.time()
        request_id = datetime.now().strftime('%Y%m%d%H%M%S%f')
        
        # 确保 Ollama 服务运行
        if not check_ollama_service():
            if not start_ollama_service():
                raise Exception("无法启动 Ollama 服务")
            logger.info("Ollama 服务已自动启动")
        
        # 获取可用模型列表
        models_response = requests.get('http://localhost:11434/api/tags')
        models = models_response.json()['models']
        default_model = models[0]['name'] if models else 'deepseek-r1:7b'
        
        data = request.json
        user_message = data.get('message', '')
        custom_prompt = data.get('customPrompt', '').strip()
        skill_prompt = data.get('skillPrompt', '').strip()  # 新增：技能附带 Prompt
        file_content = data.get('fileContent', '').strip()  # 新增：上传文件内容
        selected_model = data.get('model', default_model)
        
        logger.info(f"请求 ID: {request_id}")
        logger.info(f"收到用户消息: {user_message}")
        if file_content:
            logger.info(f"本次请求附带文件内容，长度: {len(file_content)} 字符")
        if skill_prompt:
            logger.info(f"本次请求附带技能 Prompt，长度: {len(skill_prompt)} 字符")
        
        # 构建提示，要求模型返回带思考过程的回答，并标记重要内容
        system_prompt = """请在回答问题时：
1. 将你的思考过程用<think>标签包裹
2. 将重要的内容、关键点用**加粗标记**

格式示例：
<think>
思考过程：
1. 分析问题要点
2. 查找相关信息
3. 形成解决方案
</think>

这是一个示例回答，其中**这部分是重要内容**，需要特别注意。
普通文本使用默认样式，而**重要的定义**和**关键概念**使用加粗标记。

实际答案内容..."""

        # 如果有技能 Prompt，添加到系统提示最前面（用户预先保存的指令）
        if skill_prompt:
            system_prompt = f"{skill_prompt}\n\n{system_prompt}"

        # 如果有自定义 prompt，添加到系统提示中
        if custom_prompt:
            system_prompt = f"{custom_prompt}\n\n{system_prompt}"

        # 如果有上传的文件内容，作为上下文参考附加到提示中（访问文件功能）
        if file_content:
            system_prompt = f"以下是用户上传的文件内容，请优先基于这些文件内容来回答用户的问题：\n\n{file_content}\n\n{system_prompt}"

        full_prompt = f"{system_prompt}\n\n用户问题：{user_message}"
        
        # Ollama API 调用
        logger.info(f"开始调用 Ollama API...")
        api_start_time = time.time()
        
        response = requests.post('http://localhost:11434/api/generate', 
            json={
                "model": selected_model,
                "prompt": full_prompt,
                "stream": False
            })
        
        api_duration = time.time() - api_start_time
        total_duration = time.time() - start_time
        logger.info(f"Ollama API 调用完成，耗时: {api_duration:.2f}秒")
        
        if response.status_code == 200:
            bot_response = response.json()['response']
            # 在返回的思考过程中添加时间信息
            bot_response = bot_response.replace('<think>', f'<think>\n(API: {api_duration:.2f}s, 总计: {total_duration:.2f}s)\n')
            
            logger.info(f"AI 回复: {bot_response[:100]}..." if len(bot_response) > 100 else f"AI 回复: {bot_response}")
            
            return jsonify({
                "response": bot_response,
                "status": "success",
                "request_id": request_id,
                "timing": {
                    "api_duration": f"{api_duration:.2f}s",
                    "total_duration": f"{total_duration:.2f}s"
                }
            })
        else:
            error_msg = f"Ollama API 错误，状态码: {response.status_code}"
            logger.error(error_msg)
            logger.error(f"错误详情: {response.text}")
            return jsonify({
                "response": "发生错误",
                "status": "error",
                "error": error_msg,
                "request_id": request_id
            })
            
    except Exception as e:
        logger.exception("处理请求时发生错误")
        return jsonify({
            "response": f"错误: {str(e)}",
            "status": "error",
            "request_id": request_id if 'request_id' in locals() else None
        })

# ==================== 访问文件功能 ====================
@app.route('/upload', methods=['POST'])
def upload_file():
    """接收用户上传的文本类文件，保存后读取其内容返回给前端"""
    try:
        if 'file' not in request.files:
            return jsonify({"status": "error", "message": "未选择文件"}), 400
        file = request.files['file']
        if not file or file.filename == '':
            return jsonify({"status": "error", "message": "未选择文件"}), 400
        
        # 校验扩展名是否在允许的文本类范围内
        ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
        if ext not in ALLOWED_TEXT_EXTENSIONS:
            return jsonify({
                "status": "error",
                "message": f"不支持的文件类型: {ext or '未知'}，仅支持文本类文件（txt/md/py/js/json 等）"
            }), 400
        
        # 保存文件（时间戳前缀 + 安全文件名，避免重名与路径穿越）
        safe_name = f"{int(time.time() * 1000)}_{secure_filename(file.filename)}"
        save_path = os.path.join(UPLOAD_FOLDER, safe_name)
        file.save(save_path)
        
        # 读取文本内容
        content = read_text_content(save_path)
        logger.info(f"文件上传成功: {file.filename} -> {save_path} ({os.path.getsize(save_path)} bytes)")
        
        return jsonify({
            "status": "success",
            "filename": file.filename,
            "file_id": safe_name,
            "content": content,
            "size": os.path.getsize(save_path)
        })
    except Exception as e:
        logger.exception("上传文件失败")
        return jsonify({"status": "error", "message": str(e)}), 500

def read_text_content(file_path):
    """读取文本文件内容：限制大小、自动尝试常见编码"""
    try:
        with open(file_path, 'rb') as f:
            raw = f.read(MAX_FILE_READ_SIZE)
        truncated = os.path.getsize(file_path) > MAX_FILE_READ_SIZE
        # 依次尝试常见编码
        for encoding in ('utf-8', 'gbk', 'latin-1'):
            try:
                content = raw.decode(encoding)
                break
            except (UnicodeDecodeError, UnicodeError):
                continue
        else:
            content = raw.decode('utf-8', errors='replace')
        if truncated:
            content += f"\n\n[注意：文件较大，已截取前 {MAX_FILE_READ_SIZE // 1024}KB 内容]"
        return content
    except Exception as e:
        logger.error(f"读取文件内容失败: {file_path} - {str(e)}")
        return ""

# ==================== skill 技能功能 ====================
def load_skills():
    """从 JSON 文件加载技能列表"""
    if not os.path.exists(SKILLS_FILE):
        return []
    try:
        with open(SKILLS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception as e:
        logger.error(f"加载技能库失败: {str(e)}")
        return []

def save_skills(skills):
    """将技能列表持久化到 JSON 文件"""
    with open(SKILLS_FILE, 'w', encoding='utf-8') as f:
        json.dump(skills, f, ensure_ascii=False, indent=2)

@app.route('/skills', methods=['GET'])
def get_skills():
    """获取全部技能"""
    return jsonify({
        "status": "success",
        "skills": load_skills()
    })

@app.route('/skills', methods=['POST'])
def add_skill():
    """添加新技能：名称 + Prompt 内容"""
    try:
        data = request.json
        name = (data.get('name') or '').strip()
        prompt = (data.get('prompt') or '').strip()
        if not name:
            return jsonify({"status": "error", "message": "技能名称不能为空"}), 400
        if not prompt:
            return jsonify({"status": "error", "message": "技能 Prompt 不能为空"}), 400
        
        skills = load_skills()
        skill = {
            "id": f"skill_{int(time.time() * 1000)}",
            "name": name,
            "prompt": prompt,
            "created_at": datetime.now().isoformat()
        }
        skills.append(skill)
        save_skills(skills)
        logger.info(f"添加技能: {name}")
        return jsonify({"status": "success", "skill": skill})
    except Exception as e:
        logger.exception("添加技能失败")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/skills/<skill_id>', methods=['DELETE'])
def delete_skill(skill_id):
    """删除指定技能"""
    try:
        skills = load_skills()
        skills = [s for s in skills if s.get('id') != skill_id]
        save_skills(skills)
        logger.info(f"删除技能: {skill_id}")
        return jsonify({"status": "success"})
    except Exception as e:
        logger.exception("删除技能失败")
        return jsonify({"status": "error", "message": str(e)}), 500

# ==================== 定时任务功能 ====================
def load_schedules():
    """从 JSON 文件加载定时任务列表"""
    if not os.path.exists(SCHEDULES_FILE):
        return []
    try:
        with open(SCHEDULES_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception as e:
        logger.error(f"加载定时任务失败: {str(e)}")
        return []

def save_schedules(schedules):
    """将定时任务列表持久化到 JSON 文件"""
    with open(SCHEDULES_FILE, 'w', encoding='utf-8') as f:
        json.dump(schedules, f, ensure_ascii=False, indent=2)

@app.route('/schedules', methods=['GET'])
def get_schedules():
    """获取全部定时任务"""
    return jsonify({
        "status": "success",
        "schedules": load_schedules()
    })

@app.route('/schedules', methods=['POST'])
def add_schedule():
    """创建定时任务：支持一次性 / 每天 / 每周"""
    try:
        data = request.json
        name = (data.get('name') or '').strip() or '定时提醒'
        message = (data.get('message') or '').strip()
        task_type = data.get('type', 'once')  # once / daily / weekly
        task_time = (data.get('time') or '').strip()
        
        if not message:
            return jsonify({"status": "error", "message": "提醒内容不能为空"}), 400
        if not task_time or len(task_time.split(':')) != 2:
            return jsonify({"status": "error", "message": "请设置有效的时间 (HH:MM)"}), 400
        
        schedules = load_schedules()
        task = {
            "id": f"task_{int(time.time() * 1000)}",
            "name": name,
            "message": message,
            "type": task_type,
            "time": task_time,
            "weekday": int(data.get('weekday')) if task_type == 'weekly' and data.get('weekday') is not None else None,
            "enabled": True,
            "last_triggered": "",
            "created_at": datetime.now().isoformat()
        }
        schedules.append(task)
        save_schedules(schedules)
        logger.info(f"创建定时任务: {name} - {message} ({task_type} {task_time})")
        return jsonify({"status": "success", "schedule": task})
    except Exception as e:
        logger.exception("创建定时任务失败")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/schedules/<task_id>', methods=['DELETE'])
def delete_schedule(task_id):
    """删除指定定时任务"""
    try:
        schedules = load_schedules()
        schedules = [s for s in schedules if s.get('id') != task_id]
        save_schedules(schedules)
        logger.info(f"删除定时任务: {task_id}")
        return jsonify({"status": "success"})
    except Exception as e:
        logger.exception("删除定时任务失败")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/notifications', methods=['GET'])
def get_notifications():
    """前端轮询获取待提醒通知（获取后清空队列）"""
    with notifications_lock:
        items = list(pending_notifications)
        pending_notifications.clear()
    return jsonify({
        "status": "success",
        "notifications": items
    })

def scheduler_loop():
    """后台线程：每隔 20 秒检查一次定时任务，到期的任务进入待通知队列"""
    while True:
        try:
            check_schedules()
        except Exception as e:
            logger.error(f"定时任务检查出错: {str(e)}")
        time.sleep(20)

def check_schedules():
    """检查所有定时任务是否到期，到期则加入待通知队列"""
    schedules = load_schedules()
    if not schedules:
        return
    now = datetime.now()
    current_time = now.strftime('%H:%M')
    today_key = now.strftime('%Y-%m-%d')
    weekday = now.weekday()  # 0=周一 ... 6=周日
    
    changed = False
    for task in schedules:
        if not task.get('enabled', True):
            continue
        task_time = task.get('time', '')
        task_type = task.get('type', 'once')
        last = task.get('last_triggered', '')
        
        should_trigger = False
        if task_type == 'once':
            # 一次性任务：到时间触发一次
            if task_time == current_time and last != f"{today_key} {current_time}":
                should_trigger = True
        elif task_type == 'daily':
            # 每日任务：每天该时间触发一次
            if task_time == current_time and not last.startswith(today_key):
                should_trigger = True
        elif task_type == 'weekly':
            # 每周任务：指定星期几该时间触发一次
            if task.get('weekday') == weekday and task_time == current_time and not last.startswith(today_key):
                should_trigger = True
        
        if should_trigger:
            task['last_triggered'] = f"{today_key} {current_time}"
            changed = True
            with notifications_lock:
                pending_notifications.append({
                    "id": task.get('id'),
                    "name": task.get('name', '定时提醒'),
                    "message": task.get('message', ''),
                    "triggered_at": now.strftime('%Y-%m-%d %H:%M:%S')
                })
            logger.info(f"定时任务触发: {task.get('name')} - {task.get('message')}")
    
    if changed:
        save_schedules(schedules)

# ==================== 分支功能 ====================
@app.route('/conversations/<conversation_id>/branches', methods=['POST'])
def create_branch(conversation_id):
    """创建对话分支：fork_index 为分叉点在主分支 messages 中的索引"""
    try:
        data = request.json
        filename = os.path.join(CHAT_HISTORY_DIR, f'{conversation_id}.json')
        if not os.path.exists(filename):
            return jsonify({"status": "error", "message": "对话不存在"}), 404
        
        with open(filename, 'r', encoding='utf-8') as f:
            conversation = json.load(f)
        
        branches = conversation.get('branches', [])
        branch_id = data.get('branch_id') or f'{conversation_id}_b{int(time.time() * 1000)}'
        if any(b.get('branch_id') == branch_id for b in branches):
            return jsonify({"status": "error", "message": "分支已存在"}), 400
        
        branch = {
            "branch_id": branch_id,
            "name": data.get('name') or f"分支 {len(branches) + 1}",
            "fork_index": data.get('fork_index', 0),
            "messages": data.get('messages', []),
            "timestamp": datetime.now().isoformat()
        }
        branches.append(branch)
        conversation['branches'] = branches
        
        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(conversation, f, ensure_ascii=False, indent=2)
        
        logger.info(f"创建对话分支: {conversation_id} -> {branch_id}")
        return jsonify({"status": "success", "branch": branch})
    except Exception as e:
        logger.exception("创建分支失败")
        return jsonify({"status": "error", "message": str(e)}), 500

# 添加新的函数来检查 Ollama 服务状态
def check_ollama_service():
    try:
        response = requests.get('http://localhost:11434/api/version')
        return response.status_code == 200
    except:
        return False

# 修改启动 Ollama 的函数
def start_ollama_service():
    try:
        # 在 Windows 上
        if os.name == 'nt':
            ollama_path = os.path.expandvars(OLLAMA_PATH['windows'])
            if not os.path.exists(ollama_path):
                logger.error(f"Ollama 可执行文件未找到: {ollama_path}")
                return False
            
            # 不显示终端窗口
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            subprocess.Popen([ollama_path, 'serve'],
                           startupinfo=startupinfo)
        else:
            subprocess.Popen([OLLAMA_PATH['linux'], 'serve'],
                           stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        
        # 等待服务启动
        for _ in range(30):
            if check_ollama_service():
                logger.info("Ollama 服务启动成功")
                return True
            time.sleep(1)
        logger.error("Ollama 服务启动超时")
        return False
    except Exception as e:
        logger.error(f"启动 Ollama 服务失败: {str(e)}")
        return False

# 添加新的路由来检查和启动服务
@app.route('/check_ollama', methods=['GET'])
def check_ollama():
    is_running = check_ollama_service()
    return jsonify({
        "status": "running" if is_running else "stopped"
    })

@app.route('/start_ollama', methods=['POST'])
def start_ollama():
    if check_ollama_service():
        return jsonify({
            "status": "success",
            "message": "Ollama 服务已在运行"
        })
    
    if start_ollama_service():
        return jsonify({
            "status": "success",
            "message": "Ollama 服务启动成功"
        })
    else:
        return jsonify({
            "status": "error",
            "message": "Ollama 服务启动失败"
        }), 500

# 添加获取模型列表的路由
@app.route('/models', methods=['GET'])
def get_models():
    try:
        logger.info("开始获取模型列表...")
        response = requests.get('http://localhost:11434/api/tags')
        if response.status_code == 200:
            models = response.json().get('models', [])
            # 只记录模型名称和大小
            model_info = [f"{model.get('name')}({model.get('size', 'unknown size')})" for model in models]
            logger.info(f"可用模型: {', '.join(model_info)}")
            return jsonify({
                "status": "success",
                "models": models
            })
        else:
            logger.error(f"获取模型列表失败，状态码: {response.status_code}")
            return jsonify({
                "status": "error",
                "message": "获取模型列表失败"
            }), 500
    except Exception as e:
        logger.exception("获取模型列表时发生错误")
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500

# 添加保存和加载聊天记录的函数
def save_conversation(conversation_id, title, messages, branches=None):
    try:
        filename = os.path.join(CHAT_HISTORY_DIR, f'{conversation_id}.json')
        data = {
            'id': conversation_id,
            'title': title,
            'messages': messages,
            'branches': branches or [],  # 新增：保存对话分支
            'timestamp': datetime.now().isoformat()
        }
        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        logger.info(f"保存对话记录: {filename}")
        return True
    except Exception as e:
        logger.error(f"保存对话记录失败: {str(e)}")
        return False

def load_conversations():
    try:
        conversations = []
        for filename in os.listdir(CHAT_HISTORY_DIR):
            if filename.endswith('.json'):
                with open(os.path.join(CHAT_HISTORY_DIR, filename), 'r', encoding='utf-8') as f:
                    conversation = json.load(f)
                    conversations.append(conversation)
        # 按时间戳排序，最新的在前
        conversations.sort(key=lambda x: x.get('timestamp', ''), reverse=True)
        return conversations
    except Exception as e:
        logger.error(f"加载对话记录失败: {str(e)}")
        return []

def delete_conversation(conversation_id):
    try:
        filename = os.path.join(CHAT_HISTORY_DIR, f'{conversation_id}.json')
        if os.path.exists(filename):
            os.remove(filename)
            logger.info(f"删除对话记录: {filename}")
            return True
        return False
    except Exception as e:
        logger.error(f"删除对话记录失败: {str(e)}")
        return False

# 添加新的路由处理聊天记录
@app.route('/conversations', methods=['GET'])
def get_conversations():
    try:
        conversations = load_conversations()
        return jsonify({
            "status": "success",
            "conversations": conversations
        })
    except Exception as e:
        logger.exception("获取对话记录失败")
        return jsonify({
            "status": "error",
            "message": str(e)
        })

@app.route('/conversations/<conversation_id>', methods=['POST'])
def save_chat(conversation_id):
    try:
        data = request.json
        success = save_conversation(
            conversation_id,
            data.get('title', '新对话'),
            data.get('messages', []),
            data.get('branches')  # 新增：保存对话分支
        )
        return jsonify({
            "status": "success" if success else "error"
        })
    except Exception as e:
        logger.exception("保存对话记录失败")
        return jsonify({
            "status": "error",
            "message": str(e)
        })

@app.route('/conversations/<conversation_id>', methods=['DELETE'])
def delete_chat(conversation_id):
    try:
        success = delete_conversation(conversation_id)
        return jsonify({
            "status": "success" if success else "error"
        })
    except Exception as e:
        logger.exception("删除对话记录失败")
        return jsonify({
            "status": "error",
            "message": str(e)
        })

if __name__ == '__main__':
    logger.info("启动服务器...")
    # 启动定时任务检查线程（后台守护线程）
    scheduler_thread = threading.Thread(target=scheduler_loop, daemon=True)
    scheduler_thread.start()
    logger.info("定时任务检查线程已启动")
    app.run(debug=True, port=5000)
