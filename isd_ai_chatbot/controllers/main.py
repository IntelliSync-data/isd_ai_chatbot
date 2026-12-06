# -*- coding: utf-8 -*-
import json
import logging
import os
import time
import uuid
from datetime import datetime

from odoo import http
from odoo.http import request
from odoo.modules.module import get_module_path

from ..services.engine import ChatEngine
from ..services.lead_extract import find_phone
from ..services.text import clean_phone, valid_email, valid_session_id

_logger = logging.getLogger(__name__)

# Per-process counters: with several Odoo workers each keeps its own, so the
# real ceiling is the limit times the worker count. Enough to stop a script
# from burning the language-model quota.
_BUCKETS = {}
ASSET_FIELDS = ('avatar', 'icon_toggle', 'icon_chat', 'icon_phone', 'icon_zalo', 'icon_messenger')
STATIC_DIR = os.path.join(get_module_path('isd_ai_chatbot') or '', 'static', 'src')


def _client_ip():
    # Behind a proxy, Odoo's proxy_mode has already put the real address
    # here. Reading X-Forwarded-For directly, as chatbot_ai_rag did, lets
    # anyone dodge the rate limit by sending a different header each time.
    return request.httprequest.remote_addr or 'unknown'


def _rate_ok(bucket, limit, window):
    now = time.time()
    if len(_BUCKETS) > 5000:
        for key in [k for k, v in _BUCKETS.items() if now > v[1]]:
            _BUCKETS.pop(key, None)
    key = '%s:%s' % (bucket, _client_ip())
    entry = _BUCKETS.get(key)
    if not entry or now > entry[1]:
        _BUCKETS[key] = [1, now + window]
        return True
    if entry[0] >= limit:
        return False
    entry[0] += 1
    return True


def _json(data, status=200):
    return request.make_response(json.dumps(data, ensure_ascii=False), status=status,
                                 headers=[('Content-Type', 'application/json; charset=utf-8')])


def _body():
    try:
        return json.loads(request.httprequest.get_data() or b'{}')
    except ValueError:
        return {}


def _omnichat():
    """Omnichat's conversations, when it is installed: website chats then go to its inbox."""
    if 'omnichat.conversation' not in request.env:
        return None
    return request.env['omnichat.conversation'].sudo()


def _last_id(conv):
    return max(conv.message_ids.ids, default=0)


def _origin_allowed(config):
    allowed = config._allowed_origins()
    origin = (request.httprequest.headers.get('Origin') or '').rstrip('/')
    if not allowed or not origin:
        return True
    base = request.env['ir.config_parameter'].sudo().get_param('web.base.url', '').rstrip('/')
    return origin in allowed or origin == base


class IsdAiChatbotController(http.Controller):

    # --------------------------------------------------------------- widget
    def _static(self, rel_path, content_type):
        with open(os.path.join(STATIC_DIR, rel_path), 'rb') as fh:
            data = fh.read()
        return request.make_response(data, headers=[
            ('Content-Type', content_type),
            # Short, so a fix reaches sites embedding the widget the same day
            ('Cache-Control', 'public, max-age=300'),
            ('Access-Control-Allow-Origin', '*'),
        ])

    @http.route('/isd_ai_chatbot/widget.js', type='http', auth='public', methods=['GET'], csrf=False)
    def widget_js(self, **kw):
        return self._static('js/widget.js', 'application/javascript; charset=utf-8')

    @http.route('/isd_ai_chatbot/widget.css', type='http', auth='public', methods=['GET'], csrf=False)
    def widget_css(self, **kw):
        return self._static('css/widget.css', 'text/css; charset=utf-8')

    @http.route('/isd_ai_chatbot/asset/<string:field>', type='http', auth='public', methods=['GET'], csrf=False)
    def asset(self, field, **kw):
        """The avatar and button icons. Served here rather than through
        /web/image, which would need public read access to the settings
        record - and with it the API keys."""
        if field not in ASSET_FIELDS:
            return request.not_found()
        config = request.env['isd.ai.chatbot.config'].sudo().get_config()
        if not config[field]:
            return request.not_found()
        stream = request.env['ir.binary']._get_image_stream_from(config, field)
        response = stream.get_response()
        response.headers['Access-Control-Allow-Origin'] = '*'
        response.headers['Cache-Control'] = 'public, max-age=3600'
        return response

    @http.route('/isd_ai_chatbot/api/config', type='http', auth='public', methods=['GET'], csrf=False, cors='*')
    def public_config(self, **kw):
        cfg = request.env['isd.ai.chatbot.config'].sudo().get_config()
        base = request.env['ir.config_parameter'].sudo().get_param('web.base.url', '').rstrip('/')

        def asset_url(field):
            return '%s/isd_ai_chatbot/asset/%s?v=%s' % (base, field, int(cfg.write_date.timestamp())) \
                if cfg[field] else ''

        def texts(field):
            return {'vi': cfg._text(field, 'vi'), 'en': cfg._text(field, 'en')}

        return _json({
            'botTitle': cfg.bot_title or 'AI Assistant',
            'botSubtitle': cfg.bot_subtitle or '',
            'primaryColor': cfg.primary_color or '#0b53cb',
            'secondaryColor': cfg.secondary_color or '#1d4ed8',
            'avatarUrl': asset_url('avatar'),
            'greeting': texts('greeting'),
            'welcome': texts('welcome_message'),
            'suggested': {'vi': cfg._suggested_questions('vi'), 'en': cfg._suggested_questions('en')},
            'buttons': {
                'chat': bool(cfg.show_chat_button),
                'phone': cfg.phone or '',
                'zalo': cfg.zalo_link or '',
                'messenger': cfg.messenger_link or '',
            },
            'colors': {
                'toggle': cfg.color_toggle, 'chat': cfg.color_chat, 'phone': cfg.color_phone,
                'zalo': cfg.color_zalo, 'messenger': cfg.color_messenger,
            },
            'icons': {k: asset_url('icon_%s' % k) for k in ('toggle', 'chat', 'phone', 'zalo', 'messenger')},
            # Website chats go to the Omnichat inbox, where a person can answer them
            'liveChat': bool(_omnichat() is not None
                             and request.env['omnichat.account'].sudo()._omni_website_account()),
        })

    # ----------------------------------------------------------------- chat
    @http.route('/isd_ai_chatbot/api/chat', type='http', auth='public', methods=['POST', 'OPTIONS'],
                csrf=False, cors='*')
    def chat(self, **kw):
        config = request.env['isd.ai.chatbot.config'].sudo().get_config()
        if not _origin_allowed(config):
            return _json({'ok': False, 'error': 'origin not allowed'}, 403)
        if not _rate_ok('chat', 25, 60):
            return _json({'ok': False, 'error': 'Too many messages, please wait a moment.'}, 429)
        body = _body()
        text = str(body.get('message') or '').strip()[:1000]
        if not text:
            return _json({'ok': False, 'error': 'empty message'}, 400)
        session_id = valid_session_id(body.get('session_id')) or uuid.uuid4().hex

        conv = request.env['isd.ai.chatbot.conversation'].sudo()._get_or_create(
            session_id, 'website', user_ip=_client_ip(),
            user_agent=(request.httprequest.user_agent.string or '')[:250],
            page_url=str(body.get('page_url') or '')[:500] or False)
        omni = _omnichat()
        if omni is not None and omni._website_inbound(conv, text):
            # A person is answering this visitor in the Omnichat inbox: no AI
            conv._log_message('user', text)
            return _json({'ok': True, 'sessionId': session_id, 'reply': '', 'live': True,
                          'lang': conv.lang or 'vi', 'lastId': _last_id(conv)})
        live_available = bool(omni is not None and omni._website_live_available())
        try:
            result = ChatEngine(request.env).reply(conv, text, lang_hint=str(body.get('lang') or ''),
                                                   live_available=live_available)
        except Exception:
            _logger.exception("isd_ai_chatbot: chat failed for session %s", session_id)
            return _json({'ok': False, 'error': 'The assistant is unavailable right now.'}, 500)
        live = False
        if omni is not None:
            omni._website_ai_replied(conv, result['reply'])
            if result.get('lead_captured') and live_available:
                # Details typed in the chat rather than the form: the same hand-over
                live = omni._website_lead(conv, conv.lead_id)
        return _json({
            'ok': True,
            'sessionId': session_id,
            'reply': result['reply'],
            'lang': result['lang'],
            'citations': result.get('citations') or [],
            'showLeadForm': bool(result.get('show_lead_form')),
            'leadCaptured': bool(result.get('lead_captured')),
            'liveAvailable': live_available,
            'live': live,
            'provider': result.get('provider') or '',
            'lastId': _last_id(conv),
        })

    @http.route('/isd_ai_chatbot/api/history', type='http', auth='public', methods=['POST', 'OPTIONS'],
                csrf=False, cors='*')
    def history(self, **kw):
        """The chat so far, for a page reload; with after_id, only what came since (an agent's answers)."""
        config = request.env['isd.ai.chatbot.config'].sudo().get_config()
        if not _origin_allowed(config):
            return _json({'ok': False, 'error': 'origin not allowed'}, 403)
        if not _rate_ok('history', 60, 60):
            return _json({'ok': False, 'error': 'Too many requests, please wait a moment.'}, 429)
        body = _body()
        session_id = valid_session_id(body.get('session_id'))
        conv = session_id and request.env['isd.ai.chatbot.conversation'].sudo().search(
            [('session_id', '=', session_id), ('status', '=', 'active')], order='id desc', limit=1)
        if not conv:
            return _json({'ok': True, 'messages': [], 'live': False, 'lastId': 0})
        try:
            after = int(body.get('after_id') or 0)
        except (TypeError, ValueError):
            after = 0
        domain = [('conversation_id', '=', conv.id), ('id', '>', after)]
        messages = request.env['isd.ai.chatbot.message'].sudo().search(domain, order='id desc', limit=60)
        omni = _omnichat()
        return _json({
            'ok': True,
            'messages': [{'id': m.id, 'role': m.role, 'text': m.content or ''} for m in reversed(messages)],
            'live': bool(omni is not None and omni._website_is_live(conv)),
            'lastId': _last_id(conv),
            'lang': conv.lang or 'vi',
        })

    @http.route('/isd_ai_chatbot/api/lead', type='http', auth='public', methods=['POST', 'OPTIONS'],
                csrf=False, cors='*')
    def submit_lead(self, **kw):
        """The contact form in the widget. Name, plus a phone or an email."""
        config = request.env['isd.ai.chatbot.config'].sudo().get_config()
        if not _origin_allowed(config):
            return _json({'ok': False, 'error': 'origin not allowed'}, 403)
        if not _rate_ok('lead', 5, 600):
            return _json({'ok': False, 'error': 'Too many requests, please try again later.'}, 429)
        body = _body()
        name = str(body.get('name') or '').strip()[:100]
        email = valid_email(body.get('email'))
        phone = clean_phone(str(body.get('phone') or '')) or find_phone(str(body.get('phone') or ''))
        if not name or not (email or phone):
            return _json({'ok': False, 'error': 'name and a phone or email are required'}, 400)

        session_id = valid_session_id(body.get('session_id')) or uuid.uuid4().hex
        conv = request.env['isd.ai.chatbot.conversation'].sudo()._get_or_create(
            session_id, 'website', user_ip=_client_ip())
        vals = {'lead_name': name, 'lead_state': 'done'}
        if email:
            vals['lead_email'] = email
        if phone:
            vals['lead_phone'] = phone
        topic = str(body.get('message') or '').strip()[:500]
        if topic:
            vals['lead_topic'] = topic
        when = str(body.get('datetime') or '').strip()
        if when:
            try:
                vals['lead_datetime'] = datetime.strptime(when[:16], '%Y-%m-%dT%H:%M').strftime('%Y-%m-%d %H:%M:00')
            except ValueError:
                pass
        conv.write(vals)
        if topic:
            conv._log_message('user', topic)
        lead = conv._upsert_lead()
        omni = _omnichat()
        # During live chat hours a person takes the chat in the Omnichat inbox
        live = bool(omni is not None and omni._website_lead(conv, lead))
        return _json({'ok': True, 'sessionId': session_id, 'leadId': lead.id, 'live': live,
                      'lastId': _last_id(conv)})
