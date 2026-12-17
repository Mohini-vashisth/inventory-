"""The owners' assistant page. The work happens in materials/assistant.py; this keeps the log."""

import logging
import uuid

import anthropic
from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse

from .. import assistant
from ..decorators import redirect_to_admin_login, staff_required
from ..models import AssistantExchange

logger = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 2000
HISTORY_TURNS = 10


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
            earlier = mine.filter(conversation=conversation, error='').order_by('-pk')[:HISTORY_TURNS]
            history = [(x.question, x.answer) for x in reversed(earlier)]
            try:
                result = assistant.ask(question, history)
            except anthropic.APIError as error:
                logger.warning('Assistant call failed: %s', error)
                result = {'error': f'{type(error).__name__}: {error}'[:500]}
            AssistantExchange.objects.create(user=request.user, conversation=conversation, question=question, **result)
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
        'ready': bool(settings.ANTHROPIC_API_KEY),
        'max_chars': MAX_QUESTION_CHARS,
    })
