"""Explicit compatibility adapter for the existing combinadas routes.

Registered at application setup by the existing composition root. One set of
handlers owns old and new URLs; no second sports feed or request-time monkeypatch.
"""
from __future__ import annotations
import uuid
import re
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask import Blueprint, current_app, g, jsonify, redirect, render_template, request, session
from itsdangerous import BadData, URLSafeSerializer
from engines import client_combi_store as store
from engines.combi_advisor_engine import CombiError, CONTRACT
from engines.security_engine import validate_csrf
from engines.combi_draft_review import review_draft
from engines.combi_refresh_contract import evidence as combi_evidence, valid_until as combi_valid_until, selection_state, original_label


def create_client_combi_blueprint(db_path, current_user_resolver=None):
    bp = Blueprint('client_combis', __name__)

    def current_user():
        """Resolve identity through the application's live session validator."""
        if not callable(current_user_resolver):
            return None
        try:
            user = current_user_resolver()
        except Exception:
            return None
        if not isinstance(user, dict) or not str(user.get('id') or '').strip():
            return None
        return user

    def current_user_id(required=False):
        user = current_user()
        user_id = str(user.get('id') or '').strip() if user else ''
        if required and not user_id:
            raise CombiError('AUTH_REQUIRED', 'Inicia sesión para continuar.', 401)
        return user_id

    def values():
        if request.content_length is not None and request.content_length > 65536:
            raise CombiError('PAYLOAD_TOO_LARGE', 'El formulario es demasiado grande.', 413)
        if request.is_json:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                raise CombiError('INVALID_PAYLOAD', 'El cuerpo debe ser un objeto JSON.')
            return data
        data = request.form.to_dict()
        data['pick_ids'] = request.form.getlist('pick_ids')
        return data

    def mutation_guard(data):
        user_id = current_user_id(required=True)
        token = request.headers.get('X-CSRF-Token') or request.headers.get('X-CSRFToken') or data.get('csrf_token')
        if not validate_csrf(session, token):
            raise CombiError('CSRF_REQUIRED', 'La sesión ha cambiado. Recarga la página antes de continuar.', 403)
        return user_id

    def receipt_for(actor):
        # Only identify what our own form showed to this account. Never use
        # this receipt for admission, pricing, revision, or persistence.
        return URLSafeSerializer(current_app.secret_key, salt='combi-shown-v1:' + actor)

    def verify_display(actor, submitted, resolved, result):
        try:
            token = submitted.get('shown_choices')
            if not isinstance(token, str) or not 1 <= len(token) <= 12000:
                raise ValueError
            shown = receipt_for(actor).loads(token)
            if not isinstance(shown, dict) or not 1 <= len(shown) <= 15:
                raise ValueError
        except (BadData, ValueError):
            return {pid: None for pid in resolved}
        # Preview and page assembly have separate server reads. Refuse a
        # replacement observed on either one, including a changed clock.
        previewed = {p['id']: p for p in (result or {}).get('legs', [])}
        changes = {}
        for pid, leg in resolved.items():
            prior = shown.get(pid)
            if prior and (prior[0] != combi_evidence(leg)
                          or (result and (pid not in previewed or prior[0] != combi_evidence(previewed[pid])))):
                changes[pid] = prior[1]
        return changes

    def response_page(result=None, error='', status=200, submitted=None, review=None, refresh=False):
        submitted = submitted if isinstance(submitted, dict) else {}
        raw_selected = submitted.get('pick_ids') or []
        raw_selected = raw_selected.split(',') if isinstance(raw_selected,str) else raw_selected
        raw_selected = [p for p in raw_selected[:200] if isinstance(p,str) and 0<len(p)<=180] if isinstance(raw_selected,list) else []
        entry_pick=request.args.get('pick','')
        if not submitted and not result and entry_pick.startswith('market:') and len(entry_pick)<=180:
            raw_selected=[entry_pick]
        filters = {f: str(submitted.get(f, request.args.get(f,'')))[:160] for f in ('q','day','league','page','date_mode')}
        if not request.args.get('pick'):
            filters['target'] = request.args.get('match_id','')[:180]
        read_failure = None
        try:
            actor = current_user_id()
            center = store.read_center(db_path, actor, catalogue_filters=filters, selected=raw_selected)
        except CombiError as exc:
            error, status = str(exc), exc.status
            read_failure = exc.code
            center = {'capabilities':{'plan':'FREE','can_build':False,'can_suggest':False,'max_legs':0},
                      'candidates':[], 'blocked':[], 'saved':[], 'sample_limit':200, 'signed_in':False}
        submitted = submitted if isinstance(submitted, dict) else {}
        selected = submitted.get('pick_ids') or []
        if isinstance(selected, str):
            selected = selected.split(',')
        selected = list(dict.fromkeys(p for p in selected[:200] if isinstance(p, str) and 0 < len(p) <= 180)) if isinstance(selected, list) else []
        if not submitted and result:
            selected = [p['id'] for p in result['legs']]
        entry_message = ''
        target_ids = set()
        proposal_legs = []
        if not submitted and not result:
            raw_pick = request.args.get('pick', '')
            raw_match = request.args.get('match_id', '')
            raw_proposal = request.args.get('proposal', '')
            target_pick = raw_pick if len(raw_pick) <= 180 else ''
            target_match = raw_match if len(raw_match) <= 180 else ''
            if raw_proposal:
                proposal=next((p for p in center.get('provider_proposals',[]) if p['id']==raw_proposal),None)
                targeted=proposal['legs'] if proposal else []
                proposal_legs = targeted
                selected=[p['id'] for p in targeted]
                known={p['id'] for p in center['candidates']}
                center['candidates'].extend(p for p in targeted if p['id'] not in known)
                entry_message=('Propuesta seleccionada como borrador manual. Revisa las cuotas y el importe antes de guardar.'
                    if targeted else 'La propuesta ha cambiado o ya no tiene cuotas vigentes. Elige entre las opciones actuales.')
            elif raw_pick:
                targeted = [p for p in center['candidates'] if target_pick and p['id'] == target_pick]
                expected=request.args.get('evidence')
                if expected and any(combi_evidence(p)!=expected for p in targeted):
                    targeted=[]
                selected = [p['id'] for p in targeted]
                entry_message = ('Selección marcada para revisar; todavía no se ha guardado ninguna combinada.'
                                 if targeted else 'La cuota ha cambiado o ya no está disponible. Revisa las opciones actuales antes de elegir.')
            elif raw_match:
                targeted = [p for p in center['candidates'] if target_match and p['match_id'] == target_match]
                selected = [targeted[0]['id']] if len(targeted) == 1 else []
                entry_message = ('Este partido tiene varias selecciones disponibles. Elige solo una.' if len(targeted) > 1
                                 else 'Selección marcada para revisar; todavía no se ha guardado ninguna combinada.' if targeted
                                 else 'Este partido no tiene selecciones elegibles en esta lectura.')
            else:
                targeted = []
            target_ids = {p['id'] for p in targeted}
            if raw_match and not raw_pick and not targeted:
                direct = next((m for m in (center.get('catalogue') or {}).get('matches',[]) if m['id'] == target_match), None)
                if direct:
                    usable = [p for group in direct['groups'] for p in group['choices'] if p['eligible']]
                    entry_message = ('Este partido tiene cuotas disponibles. Elige solo una selección.' if usable else 'El partido aparece primero; no tiene cuotas verificables para añadirlo ahora.')
        # Keep only server-resolved choices. This layout flag grants no
        # capability. An invalid note can only force another explicit choice.
        changed = {}
        if (not refresh and submitted.get('selection_first') == '1' and selected
                and center['capabilities']['can_build'] and not review
                and submitted.get('action') != 'save' and submitted.get('mode') != 'suggest'
                and len(selected) <= center['capabilities']['max_legs']):
            resolved = {leg['id']: leg for leg in center['candidates']
                        if leg['id'] in selected and leg['id'].startswith('market:') and leg.get('eligible') is True}
            proposal_legs = [resolved[pid] for pid in selected if pid in resolved]
            changed = verify_display(actor, submitted, resolved, result)
            if changed or (result and any(pid.startswith('market:') and pid not in resolved for pid in selected)):
                result = None
                if status == 200:
                    status = 409
                    error = ('La cuota ha cambiado o no se ha podido confirmar. '
                             'Revisa las condiciones actuales y vuelve a marcar lo que quieras incluir.')
                selected = [pid for pid in selected if pid not in changed]
        shown_choices = ''
        if proposal_legs:
            shown_choices = receipt_for(actor).dumps({
                p['id']: [combi_evidence(p), str(p['odds'])] for p in proposal_legs})
        # Keep the requested option visible. Never discard the other candidates or
        # perform a new provider lookup just to populate this entry point.
        first = set(selected) | target_ids
        center['candidates'] = sorted(center['candidates'], key=lambda p: p['id'] not in first)
        known = {p['id'] for p in center['candidates']}
        state = {'selected': selected, 'stake': str(submitted.get('stake', (result or {}).get('stake', '0,10')))[:32],
                 'count': str(submitted.get('count', request.args.get('partidos', '3')))[:2],
                 'risk': str(submitted.get('risk', 'conservador'))[:20],
                 'date': str(submitted.get('date', ''))[:10],
                 'unavailable': [pid for pid in selected if pid not in known],
                 'entry_message': entry_message,
                 'proposal_legs': proposal_legs, 'changed': changed, 'shown_choices': shown_choices,
                 'expand_more': any(p['id'] in first for p in center['candidates'][6:])}
        catalogue = center.get('catalogue') or {'state':'READ_UNAVAILABLE','matches':[],'total':0,'page':1,'pages':1, **filters}
        direct_visible = {leg['id'] for m in catalogue.get('matches',[]) for group in m['groups'] for leg in group['choices'] if leg['eligible']}
        center['catalogue'] = catalogue
        state['market_retained'] = [p for p in center['candidates'] if not proposal_legs and p['id'] in selected and p['id'].startswith('market:') and p['id'] not in direct_visible]
        center['candidates'] = [p for p in center['candidates'] if not p['id'].startswith('market:')]
        if refresh:
            if status != 200:
                return jsonify({'ok':False,'error':read_failure or 'CATALOGUE_UNAVAILABLE','external_calls':0}), status
            if not center.get('signed_in') or not center['capabilities']['can_build']:
                return jsonify({'ok':False,'error':'PLAN_REQUIRED','external_calls':0}), 403
            if catalogue.get('state') in {'READ_UNAVAILABLE','SCHEMA_UNAVAILABLE'}:
                return jsonify({'ok':False,'error':'CATALOGUE_UNAVAILABLE','external_calls':0}), 503
            legs = [leg for item in catalogue.get('matches',[]) for group in item['groups'] for leg in group['choices']]
            legs += center['candidates'] + center.get('blocked',[]) + state['market_retained']
            fragment = render_template('components/combi_builder_options.html',center=center,form_state=state)
            if len(fragment.encode('utf-8')) > 1000000:
                return jsonify({'ok':False,'error':'CATALOGUE_VIEW_LIMIT','external_calls':0}), 503
            response = jsonify({'ok':True,'contract':'COMBI-CATALOGUE-REFRESH-V1',
                'as_of':center['as_of'],'external_calls':0,'poll_after_seconds':300,
                'can_suggest':bool(center['capabilities'].get('can_suggest') and len(center['candidates'])>=2),
                'catalogue':{k:catalogue.get(k) for k in ('q','day','date_mode','league','page','pages','total','truncated')},
                'selections':{leg['id']:selection_state(leg) for leg in legs if leg['id'] in selected
                    and (leg.get('selection_origin')=='customer_market_choice' or leg.get('eligible') is True)},
                'html':fragment,
                'provider_html':render_template('components/provider_proposals.html',service=center)})
            if response.calculate_content_length() > 2000000:
                return jsonify({'ok':False,'error':'CATALOGUE_VIEW_LIMIT','external_calls':0}), 503
            return response, 200
        return render_template('combis.html', data={}, center=center, preview=result, error=error,
                               form_state=state, review=review, read_failure=read_failure, request_id=uuid.uuid4().hex), status

    @bp.route('/combinadas', methods=['GET','POST'])
    def page():
        if request.method == 'GET':
            if request.args.get('borrador'):
                try:
                    review = review_draft(db_path, current_user_id(), request.args['borrador'])
                    submitted = {'pick_ids': [p['id'] for p in review['comparisons']], 'stake': review['stake']}
                    return response_page(review['preview'], review=review, submitted=submitted)
                except CombiError as exc:
                    return response_page(error=exc.message, status=exc.status)
            return response_page()
        data = {}
        try:
            data = values(); user_id = mutation_guard(data)
            if data.get('browse_day') == 'today':
                # The explicit day button uses the same authenticated browse;
                # retain selections/amount/search, never preview or save here.
                data.update(action='browse', date_mode='today', day='', page='1')
            if data.get('action') == 'browse' or 'page' in request.form:
                return response_page(submitted=data)
            if data.get('action') == 'save':
                store.save_draft(db_path,user_id,data)
                return redirect('/combinadas?guardado=1#combinadas-guardadas',code=303)
            result = store.make_preview(db_path,user_id,data)
            return response_page(result, submitted=data)
        except CombiError as exc:
            return response_page(error=exc.message,status=exc.status,submitted=data)

    @bp.get('/api/client/combinadas')
    def collection():
        try:
            uid=current_user_id(required=True)
            if request.args.get('view')=='provider':
                filters={f:request.args.get(f,'')[:160] for f in ('q','day','date_mode','league')}
                service=store.read_provider_service(db_path,uid,filters=filters)
                if not service['provider_capabilities']['can_build']:
                    raise CombiError('PLAN_REQUIRED','Consulta las funciones incluidas en tu plan.',403)
                if service['provider_read_state'] in {'READ_UNAVAILABLE','READ_LIMIT'}:
                    raise CombiError('READ_UNAVAILABLE','No hemos podido confirmar las opciones actuales.',503)
                response=jsonify({'ok':True,'contract':'COMBI-CATALOGUE-REFRESH-V1','as_of':service['as_of'],
                    'external_calls':0,'poll_after_seconds':300,'selections':{},'can_suggest':False,
                    'catalogue':{'q':service.get('provider_query',''),'day':service.get('provider_day',''),
                        'date_mode':service.get('provider_date_mode','upcoming'),'league':service.get('provider_league',''),'page':1},
                    'html':render_template('components/provider_opportunities.html',service=service)})
                if response.calculate_content_length()>2000000:
                    raise CombiError('READ_UNAVAILABLE','No hemos podido confirmar las opciones actuales.',503)
                return response
            if request.args.get('view') == 'catalogue':
                raw = request.headers.get('X-Combi-Selections','[]')
                if len(raw.encode('utf-8')) > 4096:
                    raise CombiError('INVALID_SELECTION','Revisa tus selecciones.')
                try:
                    selected = json.loads(raw)
                except (ValueError,TypeError):
                    raise CombiError('INVALID_SELECTION','Revisa tus selecciones.') from None
                if (not isinstance(selected,list) or len(selected)>15
                        or any(not isinstance(p,str) or not 1<=len(p)<=180 for p in selected)
                        or len(set(selected))!=len(selected)):
                    raise CombiError('INVALID_SELECTION','Revisa tus selecciones.')
                return response_page(submitted={'pick_ids':selected},refresh=True)
            result = store.read_center(db_path, current_user_id())
            return jsonify({'ok':True, 'combis':[d['payload'] for d in result['saved'] if not d['locked']], **result})
        except CombiError as exc:
            return jsonify({'ok':False,'error':exc.code,'message':exc.message}), exc.status

    def mutation(save=False):
        try:
            data = values(); user_id = mutation_guard(data)
            result = (store.save_draft if save else store.make_preview)(db_path,user_id,data)
            return jsonify({'ok':True,'combi':result,'contract':CONTRACT}), (201 if save and not result.get('replayed') else 200)
        except CombiError as exc:
            return jsonify({'ok':False,'error':exc.code,'message':exc.message}), exc.status

    @bp.post('/api/client/combinadas/preview')
    def preview_api():
        return mutation()

    @bp.post('/api/client/combinadas/save')
    def save_api():
        return mutation(save=True)

    @bp.get('/api/client/combinadas/<draft_id>/review')
    def review_api(draft_id):
        try:
            result = review_draft(db_path, current_user_id(required=True), draft_id)
            return jsonify({'ok': True, 'review': result})
        except CombiError as exc:
            return jsonify({'ok': False, 'error': exc.code, 'message': exc.message}), exc.status

    @bp.get('/api/shark/combi-advice')
    def advice_api():
        try:
            result = store.read_advice(db_path, current_user_id(),
                     pick_id=request.args.get('pick',''),match_id=request.args.get('match_id',''))
            return jsonify({'ok':True,'advice':result})
        except CombiError as exc:
            return jsonify({'ok':False,'error':exc.code,'message':exc.message}), exc.status

    def advice_for_template(pick_id='', match_id=''):
        cache = getattr(g, 'combi_advice_cache', {})
        lookup = (str(pick_id),str(match_id),current_user_id())
        if lookup not in cache:
            try:
                cache[lookup] = store.read_advice(db_path, lookup[2],pick_id=lookup[0],match_id=lookup[1])
            except CombiError as exc:
                cache[lookup] = {'error':exc.message}
            g.combi_advice_cache = cache
        return cache[lookup]

    @bp.app_context_processor
    def template_helpers():
        return {'combi_advice': advice_for_template, 'combi_evidence':combi_evidence,
                'combi_valid_until':combi_valid_until,'combi_original_label':original_label}

    @bp.after_app_request
    def private_responses(response):
        if request.path in {'/combis','/combinadas','/api/combis','/api/combis/build','/api/shark/combi-advice','/api/shark/ask','/shark'} or request.path.startswith('/api/client/combinadas'):
            response.headers['Cache-Control'] = 'private, no-store'
            response.vary.add('Cookie')
        return response

    def widget_reply(data):
        question = str(data.get('question') or data.get('q') or '')[:1000]
        number = re.search(r'\b(\d{1,3})\s*(?:partidos?|selecciones?|eventos?)\b', question, re.I) or re.search(r'\bcombi(?:nada)?\s+(?:de|con)\s+(\d{1,3})\b', question, re.I)
        count = int(number.group(1)) if number else 3
        risk = 'agresivo' if 'agresiv' in question.lower() else 'equilibrado' if 'equilibrad' in question.lower() else 'conservador'
        explicit_date = re.search(r'\b(20\d{2}-\d{2}-\d{2})\b', question)
        day = datetime.now(ZoneInfo('Europe/Madrid')).date()
        target_date = explicit_date.group(1) if explicit_date else (day+timedelta(days=1)).isoformat() if 'mañana' in question.lower() else day.isoformat() if re.search(r'\bhoy\b',question,re.I) else ''
        try:
            if request.method == 'POST':
                token = request.headers.get('X-CSRF-Token') or request.headers.get('X-CSRFToken') or data.get('csrf_token')
                if not validate_csrf(session, token):
                    raise CombiError('CSRF_REQUIRED', 'Recarga la página para renovar la sesión.', 403)
            result = store.make_preview(db_path, current_user_id(),
                {'mode':'suggest','count':str(count),'risk':risk,'stake':'0.10','date':target_date})
            answer = result['copy_text'] + '\n\n' + '\n'.join(result['warnings'])
            answer += '\nRevisa el borrador desde Combinadas antes de guardarlo. El perfil solo ordena cuotas; no es una predicción.'
        except CombiError as exc:
            if exc.code == 'CSRF_REQUIRED':
                return jsonify({'ok':False,'message':exc.message}), exc.status
            result = None
            answer = exc.message + ' Abre Combinadas para revisar los requisitos y las selecciones disponibles. No he guardado ni apostado nada.'
        return jsonify({'ok':True, 'shark':{'focus':'combis','answer':answer,'next_url':'/combinadas',
                        'actions':[{'label':'Revisar combinadas','href':'/combinadas'}],
                        'context':{'contract':CONTRACT,'preview':result,'external_calls':0},
                        'next_action':'Revisar; no se ha colocado ninguna apuesta.'}})

    @bp.record_once
    def adapt_legacy_routes(state):
        # Adapt three legacy combi entries and the specific widget intent at setup.
        # No duplicate URL rules, before-request interception or runtime rebinding.
        aliases = {'combis_page':('/combis',page), 'api_combis':('/api/combis',collection),
                   'api_combis_build':('/api/combis/build',preview_api)}
        for endpoint,(path,handler) in aliases.items():
            rules = list(state.app.url_map.iter_rules(endpoint)) if endpoint in state.app.view_functions else []
            if rules and any(rule.rule != path for rule in rules):
                raise RuntimeError('Unexpected legacy combi route binding: '+endpoint)
        for endpoint,(path,handler) in aliases.items():
            if endpoint in state.app.view_functions:
                state.app.view_functions[endpoint] = handler
        original_ask = state.app.view_functions.get('api_shark_ask')
        if original_ask:
            if any(rule.rule != '/api/shark/ask' for rule in state.app.url_map.iter_rules('api_shark_ask')):
                raise RuntimeError('Unexpected legacy SHARK route binding')
            def ask_adapter():
                if request.content_length is not None and request.content_length > 65536:
                    return jsonify({'ok':False,'message':'El mensaje es demasiado grande.'}), 413
                data = request.get_json(silent=True) if request.is_json else dict(request.form or request.args)
                data = data if isinstance(data, dict) else {}
                question = str(data.get('question') or data.get('q') or '')[:1000]
                if re.search(r'\bcombi(?:nada)?s?\b',question,re.I):
                    return widget_reply(data)
                return original_ask()
            state.app.view_functions['api_shark_ask'] = ask_adapter
        state.app.extensions['nemesis_combi_routes'] = {'contract':CONTRACT,'legacy_build_is_preview_only':True}

    return bp
