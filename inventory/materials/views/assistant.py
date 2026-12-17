"""The owners' assistant page. The work happens in materials/assistant.py; this keeps the log."""

import logging
import uuid

import anthropic
from django.conf import settings
from django.contrib import messages
from django.db.models import Max, Min
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.text import Truncator

from .. import assistant
from ..assistant_files import attachment_blocks, save_upload
from ..decorators import redirect_to_admin_login, staff_required
from ..models import AssistantExchange

logger = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 2000
HISTORY_TURNS = 10
SIDEBAR_CHATS = 30
SIDEBAR_FILES = 15


def _past_chats(mine):
    """[(conversation, its first question)], most recently used first."""
    groups = list(mine.values('conversation').annotate(first=Min('pk'), last=Max('pk')).order_by('-last')[:SIDEBAR_CHATS])
    first = mine.in_bulk([g['first'] for g in groups])
    return [(g['conversation'], first[g['first']].question) for g in groups]


def _recent_files(mine):
    """[(path, name, conversation it was made in)], newest first."""
    made = mine.exclude(files=[]).order_by('-pk')[:SIDEBAR_FILES]
    return [(path, name, x.conversation) for x in made for path, name in x.file_links()][:SIDEBAR_FILES]


def _conversation(value):
    try:
        return uuid.UUID(value)
    except (TypeError, ValueError):
        return None


@staff_required(on_denied=redirect_to_admin_login)
def assistant_page(request):
    mine = AssistantExchange.objects.filter(user=request.user)
    if request.method == 'POST':
        question = request.POST.get('question', '').strip()
        conversation = _conversation(request.POST.get('conversation')) or uuid.uuid4()
        if not settings.ANTHROPIC_API_KEY:
            messages.error(request, 'The assistant is not set up yet.')
        elif not question or len(question) > MAX_QUESTION_CHARS:
            messages.error(request, f'Type a question of up to {MAX_QUESTION_CHARS} characters.')
        else:
            upload = ''
            if request.FILES.get('file'):
                try:
                    upload = save_upload(request.FILES['file'])
                except ValueError as error:
                    messages.error(request, str(error))
                    return redirect(f"{reverse('assistant')}?c={conversation}")
            # Follow-up questions are about the same file, so the latest one in this chat goes along again.
            latest_upload = upload or (mine.filter(conversation=conversation).exclude(upload='')
                                       .order_by('-pk').values_list('upload', flat=True).first())
            reply_to = request.POST.get('reply_to', '')
            quoted = reply_to.isdigit() and mine.filter(pk=reply_to, conversation=conversation, error='').first()
            if quoted:   # kept in the question itself, so the chat, the log and later turns all show it
                question = f'Replying to "{Truncator(quoted.answer.replace(chr(10), " ")).chars(200)}":\n{question}'
            earlier = mine.filter(conversation=conversation, error='').order_by('-pk')[:HISTORY_TURNS]
            history = [(x.question, x.answer) for x in reversed(earlier)]
            try:
                result = assistant.ask(question, history, attachment_blocks(latest_upload) if latest_upload else ())
            except anthropic.APIError as error:
                logger.warning('Assistant call failed: %s', error)
                result = {'error': f'{type(error).__name__}: {error}'[:500]}
            AssistantExchange.objects.create(user=request.user, conversation=conversation, question=question,
                                             upload=upload, **result)
        return redirect(f"{reverse('assistant')}?c={conversation}")

    wanted = request.GET.get('c')
    if wanted == 'new':
        conversation = None
    else:   # no address: carry on with the latest one
        latest = mine.order_by('-pk').first()
        conversation = _conversation(wanted) or (latest and latest.conversation)
    return render(request, 'materials/assistant.html', {
        'exchanges': mine.filter(conversation=conversation).order_by('pk') if conversation else [],
        'conversation': conversation or '',
        'chats': _past_chats(mine),
        'recent_files': _recent_files(mine),
        'ready': bool(settings.ANTHROPIC_API_KEY),
        'max_chars': MAX_QUESTION_CHARS,
    })
