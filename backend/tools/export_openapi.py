"""Export offline API documentation without starting lifespan or opening /docs."""
import argparse
import json
from pathlib import Path
from file_platform.main import create_app
from file_platform.auth import LoginBody
from file_platform.m1 import Body, CreateUser, StatusBody, CreateTeam, AddMember, ChangeMember, PasswordBody
from file_platform.m2 import CreateUpload
from file_platform.jobs import CreateJob

BODY_MODELS = {
    ('/auth/login', 'post'): LoginBody,
    ('/auth/password', 'post'): PasswordBody,
    ('/users', 'post'): CreateUser,
    ('/users/{user_id}', 'patch'): StatusBody,
    ('/teams', 'post'): CreateTeam,
    ('/teams/{team_id}/members', 'post'): AddMember,
    ('/teams/{team_id}/members/{user_id}', 'patch'): ChangeMember,
    ('/spaces/{space_id}/uploads', 'post'): CreateUpload,
    ('/uploads/{upload_id}/complete', 'post'): Body,
    ('/spaces/{space_id}/jobs', 'post'): CreateJob,
}


def obj(properties, required=None):
    return {'type': 'object', 'properties': properties, 'required': required or list(properties)}


def ref(name):
    return {'$ref': '#/components/schemas/' + name}


def response(schema):
    return {'description': '成功', 'content': {'application/json': {'schema': schema}}}


def file_contract(short, method, operation):
    """Describe manual Request/Response routes using their actual M2 behavior."""
    errors = {'401':'未登录、过期或已撤销', '403':'权限、首次改密或来源/CSRF校验拒绝',
              '404':'目标不存在或无访问权限', '422':'请求格式、约束或内容校验错误', '503':'依赖服务暂不可用'}
    responses = {}
    if short == '/spaces/{space_id}/files':
        responses['200'] = response(ref('FileList'))
    elif short == '/files/{file_id}':
        responses['200'] = response(obj({'state':{'type':'string','const':'DELETED'},'recoverable':{'type':'boolean'},'purge_after':{'type':'string','format':'date-time'}},['state','recoverable']))
    elif short == '/files/{file_id}/restore':
        responses['200'] = response(obj({'state':{'type':'string','const':'RESTORED'}}))
        errors['409'] = '七天保护期已结束，不能撤回'
    elif short == '/deleted-files':
        row=obj({'id':{'type':'string'},'name':{'type':'string'},'current_version_id':{'type':'string'},
                 'space_name':{'type':'string'},'deleted_by':{'type':'string'},
                 'deleted_at':{'type':'string','format':'date-time'},'purge_after':{'type':'string','format':'date-time'},
                 'remaining_seconds':{'type':'integer','minimum':0},'can_restore':{'type':'boolean'}})
        responses['200'] = response(obj({'items':{'type':'array','items':row},'total':{'type':'integer'}}))
    elif short == '/files/{file_id}/versions':
        responses['200'] = response(obj({'items':{'type':'array','items':ref('FileVersion')}, 'total':{'type':'integer'}}))
    elif short == '/files/{file_id}/content':
        responses['307'] = {'description':'重新鉴权后跳转到固定版本；不缓存跳转。', 'headers':{
            'Location':{'schema':{'type':'string'}, 'description':'站内固定版本内容地址。'},
            'Cache-Control':{'schema':{'type':'string','const':'private, no-store'}}}}
    elif short == '/files/{file_id}/versions/{version_id}/content':
        # FastAPI assigns one ID to a multi-method route; make the offline IDs
        # unique and deterministic, independent of Python set iteration order.
        operation['operationId'] = 'version_content_' + method
        headers = {
            'ETag':{'schema':{'type':'string'}, 'description':'双引号包围 SHA-256 的强 ETag。'},
            'Accept-Ranges':{'schema':{'type':'string','const':'bytes'}},
            'Content-Disposition':{'schema':{'type':'string'}, 'description':"attachment; filename=download; filename*=UTF-8''加百分号编码文件名。"},
            'Cache-Control':{'schema':{'type':'string','const':'private, no-store'}},
            'X-Content-Type-Options':{'schema':{'type':'string','const':'nosniff'}},
            'Content-Type':{'schema':{'type':'string','const':'application/octet-stream'}},
            'Content-Length':{'schema':{'type':'integer','minimum':0}},
        }
        responses['200'] = {'description':'完整文件；HEAD 只返回头，忽略 Range。', 'headers':headers}
        if method == 'get':
            binary = {'application/octet-stream':{'schema':{'type':'string','format':'binary'}}}
            responses['200']['content'] = binary
            responses['206'] = {'description':'单个字节范围。', 'headers':{
                **headers, 'Content-Range':{'schema':{'type':'string'}, 'description':'bytes start-end/size'}}, 'content':binary}
            errors.update({'416':'无效或不支持的字节范围', '429':'全局或当前用户下载并发达到上限'})
            operation.setdefault('parameters', []).extend([
                {'name':'Range','in':'header','required':False,'schema':{'type':'string'},'description':'仅支持单个 bytes=start-end、bytes=start- 或 bytes=-suffix 范围。'},
                {'name':'If-Range','in':'header','required':False,'schema':{'type':'string'},'description':'仅精确匹配当前强 ETag 时应用 Range；日期、弱 ETag 或不匹配返回完整200。'}])
    elif short in ('/spaces/{space_id}/uploads', '/uploads/{upload_id}',
                   '/uploads/{upload_id}/content', '/uploads/{upload_id}/complete'):
        responses['201' if short == '/spaces/{space_id}/uploads' else '200'] = response(ref('Upload'))
        if method != 'get': errors['409'] = '上传状态、幂等键、名称、版本、配额或执行租约冲突'
        if (short, method) in BODY_MODELS:
            errors.update({'413':'JSON超过4096字节', '415':'需要 application/json'})
        if short == '/spaces/{space_id}/uploads':
            errors['413'] = 'JSON超过4096字节，或声明文件大小超过配置上限'
            operation.setdefault('parameters', []).append({
                'name':'Idempotency-Key','in':'header','required':True,
                'schema':{'type':'string','pattern':'^[A-Za-z0-9_-]{8,128}$'},
                'description':'同一用户的重试复用同一键；更换内容必须使用新键。'})
        if short == '/uploads/{upload_id}/complete':
            errors['429'] = '对象校验并发达到上限，请稍后重试'
            operation['description'] = (
                'VERIFYING状态确认发布；UPLOADING且对象写入租约已过期时，对已有对象只读校验后恢复发布。'
                '有效租约返回409 upload_busy；临时存储或数据库故障返回503并保留待核对记录。'
                '重试复用同一上传ID；COMPLETED重复确认不创建新版本，不重复计费。')
        if method == 'put':
            operation['requestBody'] = {'required':True,'content':{'application/octet-stream':{'schema':{'type':'string','format':'binary'}}}}
            errors.update({'415':'需要 application/octet-stream', '429':'上传并发达到上限'})
    else:
        raise AssertionError((short, method))
    responses.update({code:{'description':description,'content':{'application/json':{'schema':ref('Error')}}}
                      for code,description in errors.items()})
    if '416' in responses:
        responses['416']['headers'] = {'Content-Range':{'schema':{'type':'string'},'description':'bytes */size'}}
    if method == 'head':
        for item in responses.values(): item.pop('content', None)
    operation['responses'] = responses


def build():
    spec = create_app().openapi()
    spec['info']['description'] = (
        '离线导出：运行时 /docs、/redoc 和 /openapi.json 保持关闭。'
        'Cookie 为 Secure、HttpOnly、SameSite=Strict；所有写请求校验精确 Origin 与会话绑定 X-CSRF-Token。'
        '先 GET /api/v1/auth/csrf 取得令牌；首次登录使用服务端临时 Cookie。'
        '新账号仅可访问 me/csrf/logout/password，改密后全部旧会话失效且必须重新登录。'
        '权限由服务端按最新账号、活动成员和精确范围校验，平台管理权不授予团队空间读取。'
        '时间字段保存 UTC；审计 created_at 当前序列化不含时区后缀，客户端应按 UTC 解释。'
    )
    schemas = spec.setdefault('components', {}).setdefault('schemas', {})
    spec['components']['securitySchemes'] = {
        'sessionCookie': {'type': 'apiKey', 'in': 'cookie', 'name': '__Host-fp-session'}
    }
    string, boolean, integer = {'type':'string'}, {'type':'boolean'}, {'type':'integer'}
    nullable = {'anyOf':[string, {'type':'null'}]}
    schemas['ImageJob'] = obj(dict(id=string,kind={'type':'string','enum':['THUMBNAIL','COMPRESS']},
        state={'type':'string','enum':['QUEUED','RUNNING','SUCCEEDED','FAILED','CANCELLED']},
        input_name=string,input_version_id=string,input_version_no=integer,created_by=string,
        created_at={'type':'string','format':'date-time'},finished_at=nullable,result_file_id=nullable,result_version_id=nullable,
        attempts=integer,error_code=nullable,error_message=nullable,can_cancel=boolean,can_retry=boolean))
    schemas.update({
        'SessionUser': obj(dict(id=string, username=string, display_name=string, must_change_password=boolean)),
        'User': obj(dict(id=string, username=string, display_name=string, must_change_password=boolean,
                         status={'type':'string','enum':['ACTIVE','DISABLED']})),
        'Team': obj(dict(id=string, name=string, status={'type':'string','enum':['ACTIVE','ARCHIVED']}, can_manage_members=boolean)),
        'Member': obj(dict(user_id=string, username=string, display_name=string, status={'type':'string','enum':['ACTIVE','DISABLED']},
                           role_id={'type':'string','enum':['team_reader','team_collaborator','team_owner']})),
        'Space': obj(dict(id=string, name=string, kind={'type':'string','enum':['PERSONAL','TEAM']}, owner_user_id=nullable, team_id=nullable,
                         revision={'type':'integer','minimum':1})),
        'AuditEvent': obj(dict(id=string, created_at={'type':'string','format':'date-time'}, actor_id=string, actor_username=string, action=string,
                              target_type=string, target_id=string, outcome={'type':'string','enum':['SUCCESS']}, request_id=string)),
        'Error': obj(dict(code=string, message=string, request_id=string, details={'type':'array','items':{}})),
        'Context': obj(dict(can_manage_users=boolean, can_manage_teams=boolean, can_read_audit=boolean)),
    })
    size = {'type':'integer','minimum':0}
    timestamp = {'type':'string','format':'date-time','description':'UTC；当前序列化不含时区后缀。'}
    sha256 = {'type':'string','pattern':'^[a-f0-9]{64}$'}
    schemas.update({
        'SpaceQuota': obj(dict(limit_bytes=size, used_bytes=size, reserved_bytes=size)),
        'File': obj(dict(id=string, name=string, size=size, sha256=sha256, current_version_id=string,
                         revision={'type':'integer','minimum':1}, created_at=timestamp)),
        'FileVersion': obj(dict(id=string, version_no={'type':'integer','minimum':1}, size=size, sha256=sha256, created_at=timestamp)),
        'Upload': obj(dict(id=string, state={'type':'string','enum':['CREATED','UPLOADING','VERIFYING','COMPLETED','ABORTED','EXPIRED','FAILED']},
                           expires_at=timestamp, file_id=nullable, version_id=nullable)),
        'FileList': obj(dict(items={'type':'array','items':ref('File')}, total=integer,
                             quota=ref('SpaceQuota'), can_upload=boolean, can_delete=boolean, max_file_bytes=size)),
    })
    for model in sorted(set(BODY_MODELS.values()), key=lambda item: item.__name__):
        schema = model.model_json_schema(ref_template='#/components/schemas/{model}')
        schemas.update(schema.pop('$defs', {}))
        schemas[model.__name__] = schema
    schemas['CreateUpload']['description'] = (
        'name 进行 NFC 规范化，UTF-8不超过255字节；拒绝路径、控制字符、首尾空白和保留文件名。'
        'file_id 与 base_revision 必须同时提供非null值或同时缺省/null；更新版本不得更名。'
        'size 不超过空间列表返回的 max_file_bytes；SHA-256 必须为小写十六进制。')
    schemas['CreateUpload']['properties']['name'].update(minLength=1, maxLength=255)
    # Pydantic custom validators are runtime code, not JSON Schema annotations.
    # Explicitly document the actual validated constraints without changing runtime.
    for name in ('CreateUser', 'LoginBody'):
        schemas[name]['properties']['username']['pattern'] = r'^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$'
    for name, field, minimum in [('CreateUser','password',12), ('LoginBody','password',1),
                                  ('PasswordBody','current_password',1), ('PasswordBody','new_password',12)]:
        schemas[name]['properties'][field].update(minLength=minimum, maxLength=128, writeOnly=True)
    schemas['PasswordBody']['description'] = '当前密码必须正确；新密码必须不同。成功后撤销全部旧会话并清除 Cookie。'
    schemas['CreateUser']['description'] = 'display_name 去除首尾空白且不得为空；新账号 must_change_password=true。重复规范化账号返回409。'
    schemas['CreateTeam']['description'] = 'name 去除首尾空白且不得为空；owner_username 必须为活动账号。'
    lists = {'/users':'User', '/teams':'Team', '/teams/{team_id}/members':'Member', '/spaces':'Space', '/audit-events':'AuditEvent'}
    singles = {('/users','post'):'User', ('/users/{user_id}','patch'):'User', ('/teams','post'):'Team',
               ('/teams/{team_id}','get'):'Team', ('/teams/{team_id}/members','post'):'Member',
               ('/teams/{team_id}/members/{user_id}','patch'):'Member', ('/spaces/{space_id}','get'):'Space', ('/iam/context','get'):'Context'}
    for path, methods in spec['paths'].items():
        # Multi-method routes originate from sets; stabilize serialization too.
        spec['paths'][path] = dict(sorted(methods.items()))
        if not path.startswith('/api/v1/'): continue
        short = path.removeprefix('/api/v1')
        for method, operation in methods.items():
            if method not in ('get','head','put','post','patch','delete'): continue
            operation['security'] = [] if short in ('/auth/csrf','/auth/login','/auth/logout') else [{'sessionCookie': []}]
            if method not in ('get','head'):
                operation.setdefault('parameters', []).extend([
                    {'name':'Origin','in':'header','required':True,'schema':string,'description':'必须与服务器配置来源完全相同。'},
                    {'name':'X-CSRF-Token','in':'header','required':True,'schema':{'type':'string','minLength':64,'maxLength':64},'description':'从 /auth/csrf 获取；与当前 Cookie 绑定。'}])
            if (short, method) in BODY_MODELS:
                operation['requestBody'] = {'required':True,'content':{'application/json':{'schema':ref(BODY_MODELS[(short,method)].__name__)}}}
            if 'files' in operation.get('tags', []):
                file_contract(short, method, operation)
                continue
            if 'image-jobs' in operation.get('tags', []):
                code='201' if method=='post' and short.endswith('/jobs') else '200'
                schema=obj({'items':{'type':'array','items':ref('ImageJob')},'total':integer}) if method=='get' else ref('ImageJob')
                operation['responses']={code:response(schema)}
                for status,description in {'401':'需要登录','403':'写权限或CSRF校验失败','404':'任务或空间不可访问',
                    '409':'配额、幂等标识或任务状态冲突','413':'输入图片超过20MiB或请求体过大',
                    '415':'需要application/json','422':'请求参数错误','429':'活动任务达到上限','503':'图片处理未开放或环境不可用'}.items():
                    operation['responses'][status]={'description':description,'content':{'application/json':{'schema':ref('Error')}}}
                if method=='post' and short.endswith('/jobs'):
                    operation.setdefault('parameters',[]).append({'name':'Idempotency-Key','in':'header','required':True,
                        'schema':{'type':'string','pattern':'^[A-Za-z0-9_-]{8,128}$'}})
                continue
            success = next(code for code in operation['responses'] if code.startswith('2'))
            if success != '204':
                if method == 'get' and short in lists:
                    schema = obj({'items':{'type':'array','items':ref(lists[short])}, 'total':integer})
                elif (short,method) in singles: schema = ref(singles[(short,method)])
                elif short == '/auth/csrf': schema = obj({'csrf_token':string})
                elif short == '/auth/login': schema = obj({'user':ref('SessionUser'),'csrf_token':string})
                elif short == '/auth/me': schema = obj({'user':ref('SessionUser')})
                else: raise AssertionError((path, method))
                operation['responses'][success] = response(schema)
            for code, description in {'400':'当前密码不正确（改密接口）','401':'未登录、过期或已撤销','403':'权限、首次改密或来源/CSRF校验拒绝',
                 '404':'目标不存在','409':'重复记录、最后负责人保护或状态冲突','413':'JSON请求超过4096字节','415':'需要application/json',
                 '422':'请求格式/约束错误；不会回显密码或原始输入','429':'登录限速（登录接口）','503':'依赖服务或密码处理容量暂不可用'}.items():
                if code == '400' and short != '/auth/password': continue
                if code == '429' and short != '/auth/login': continue
                if code in ('413','415') and (short, method) not in BODY_MODELS: continue
                operation['responses'][code] = {'description':description, 'content':{'application/json':{'schema':ref('Error')}}}
    return spec


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Check that committed JSON matches the exporter')
    args = parser.parse_args()
    output = Path(__file__).resolve().parents[1] / 'openapi.json'
    data = json.dumps(build(), ensure_ascii=False, indent=2) + '\n'
    if args.check:
        if output.read_text(encoding='utf-8') != data: raise SystemExit('OpenAPI artifact differs; regenerate it')
        print('OPENAPI_OK')
    else:
        output.write_text(data, encoding='utf-8', newline='\n')
        print('OpenAPI artifact exported')


if __name__ == '__main__': main()
