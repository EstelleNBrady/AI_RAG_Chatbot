import boto3
import base64
import json
import os
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo
from langchain_aws import ChatBedrock
from langchain_core.messages import HumanMessage, AIMessage, SystemMessage

dynamodb = boto3.resource('dynamodb')
table = dynamodb.Table(os.environ.get('DYNAMODB_TABLE', 'ITChatbotMemory'))

# Lazy-initialized — only created when query_knowledge_base is called,
# not during cold start for every invocation (ticket creation doesn't need it)
_bedrock_agent = None

JIRA_BASE_URL = os.environ['JIRA_BASE_URL']
JIRA_EMAIL = os.environ['JIRA_EMAIL']
JIRA_PROJECT_KEY = os.environ.get('JIRA_PROJECT_KEY', 'IT')
RTS_PHONE = os.environ.get('RTS_PHONE', '')
KNOWLEDGE_BASE_ID = os.environ['KNOWLEDGE_BASE_ID']
TICKET_OFFER_PHRASE = "OFFER_TICKET_NOW"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def is_after_hours():
    now = datetime.now(ZoneInfo('America/Chicago'))
    return now.weekday() >= 5 or now.hour >= 17 or now.hour < 8


def query_knowledge_base(query):
    """Query the Bedrock Knowledge Base directly instead of relying on Lex QnAIntent."""
    global _bedrock_agent
    try:
        if _bedrock_agent is None:
            _bedrock_agent = boto3.client('bedrock-agent-runtime', region_name='us-east-1')
        response = _bedrock_agent.retrieve(
            knowledgeBaseId=KNOWLEDGE_BASE_ID,
            retrievalQuery={'text': query},
            retrievalConfiguration={
                'vectorSearchConfiguration': {
                    'numberOfResults': 3
                }
            }
        )
        results = response.get('retrievalResults', [])
        context = "\n\n".join(
            r['content']['text']
            for r in results
            if r.get('content', {}).get('text')
        )
        if context:
            print(f"KB_RESULTS: {len(results)} chunks returned")
        return context
    except Exception as e:
        print(f"Knowledge base query error: {e}")
        return ""


def get_jira_token():
    client = boto3.client('secretsmanager', region_name='us-east-1')
    response = client.get_secret_value(SecretId=os.environ.get('JIRA_SECRET_ID', 'Jira_api_key'))
    secret_string = response['SecretString']
    try:
        secret = json.loads(secret_string)
        return (
            secret.get('Jira_api_key') or
            secret.get('jira_api_key') or
            secret.get('JIRA_API_TOKEN') or
            secret.get('token') or
            secret.get('value') or
            list(secret.values())[0]
        )
    except (json.JSONDecodeError, IndexError):
        return secret_string.strip()


def create_jira_ticket(summary, description, reporter_email=None):
    try:
        token = get_jira_token()
        credentials = base64.b64encode(f"{JIRA_EMAIL}:{token}".encode()).decode()

        # Always prepend submitter email so IT knows who filed it
        if reporter_email:
            full_description = f"Submitted by: {reporter_email}\n\n{description}"
        else:
            full_description = description

        payload = json.dumps({
            "fields": {
                "project": {"key": JIRA_PROJECT_KEY},
                "summary": summary,
                "description": {
                    "type": "doc",
                    "version": 1,
                    "content": [{
                        "type": "paragraph",
                        "content": [{"type": "text", "text": full_description}]
                    }]
                },
                "issuetype": {"name": "Service Request"}
            }
        }).encode('utf-8')
        req = urllib.request.Request(
            f"{JIRA_BASE_URL}/rest/api/3/issue",
            data=payload,
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/json"
            },
            method="POST"
        )
        with urllib.request.urlopen(req) as response:
            result = json.loads(response.read().decode())
            return result.get('key')
    except Exception as e:
        print(f"Jira error: {e}")
        return None


def get_user_id(event):
    try:
        session_attrs = event.get('sessionState', {}).get('sessionAttributes', {})
        id_token = session_attrs.get('idtokenjwt', '')
        if id_token:
            payload = id_token.split('.')[1]
            payload += '=' * (4 - len(payload) % 4)
            decoded = json.loads(base64.b64decode(payload).decode('utf-8'))
            email = decoded.get('preferred_username') or decoded.get('email') or decoded.get('sub')
            if email:
                print(f"USER_EMAIL: {email}")
                return email
    except Exception as e:
        print(f"JWT decode error: {e}")
    return event.get('sessionId', 'default-session')


def get_history(user_id):
    try:
        response = table.get_item(Key={'sessionId': user_id})
        return response.get('Item', {}).get('history', [])
    except Exception as e:
        print(f"DynamoDB get error: {e}")
        return []


def get_item(user_id):
    try:
        response = table.get_item(Key={'sessionId': user_id})
        return response.get('Item', {})
    except Exception as e:
        print(f"DynamoDB get_item error: {e}")
        return {}


def save_history(user_id, history):
    """Uses update_item so sessionStart/troubleshootCount are never overwritten."""
    if len(history) > 20:
        history = history[-20:]
    table.update_item(
        Key={'sessionId': user_id},
        UpdateExpression='SET history = :h, lastUpdated = :ts',
        ExpressionAttributeValues={
            ':h': history,
            ':ts': datetime.now().isoformat()
        }
    )


def get_awaiting_ticket(user_id):
    try:
        response = table.get_item(Key={'sessionId': user_id})
        return response.get('Item', {}).get('awaitingTicket', False)
    except:
        return False


def set_awaiting_ticket(user_id, value: bool):
    try:
        table.update_item(
            Key={'sessionId': user_id},
            UpdateExpression='SET awaitingTicket = :val',
            ExpressionAttributeValues={':val': value}
        )
    except Exception as e:
        print(f"DynamoDB awaiting ticket error: {e}")


def get_troubleshoot_count(user_id):
    try:
        response = table.get_item(Key={'sessionId': user_id})
        return response.get('Item', {}).get('troubleshootCount', 0)
    except:
        return 0


def increment_troubleshoot_count(user_id):
    try:
        table.update_item(
            Key={'sessionId': user_id},
            UpdateExpression='SET troubleshootCount = if_not_exists(troubleshootCount, :zero) + :inc',
            ExpressionAttributeValues={':zero': 0, ':inc': 1}
        )
    except Exception as e:
        print(f"DynamoDB count error: {e}")


def reset_session(user_id):
    """
    Resets counters after a ticket is created.
    Appends 'z' to the timestamp so it sorts strictly after any
    message saved in the same second, cleanly starting a new session window.
    """
    try:
        new_session_start = datetime.now().isoformat() + "z"
        table.update_item(
            Key={'sessionId': user_id},
            UpdateExpression='SET troubleshootCount = :zero, awaitingTicket = :false, sessionStart = :ts',
            ExpressionAttributeValues={
                ':zero': 0,
                ':false': False,
                ':ts': new_session_start
            }
        )
        print(f"SESSION_RESET: new sessionStart = {new_session_start}")
    except Exception as e:
        print(f"DynamoDB reset_session error: {e}")


def get_or_create_session_start(user_id):
    """
    Gets the current sessionStart from DynamoDB.
    If none exists, creates one. Returns the timestamp string.
    Must be called before current_ts is stamped.
    """
    try:
        item = table.get_item(Key={'sessionId': user_id}).get('Item', {})
        session_start = item.get('sessionStart')
        if not session_start:
            session_start = datetime.now().isoformat()
            table.update_item(
                Key={'sessionId': user_id},
                UpdateExpression='SET sessionStart = :ts',
                ExpressionAttributeValues={':ts': session_start}
            )
            print(f"SESSION_START created: {session_start}")
        else:
            print(f"SESSION_START existing: {session_start}")
        return session_start
    except Exception as e:
        print(f"DynamoDB session start error: {e}")
        return datetime.now().isoformat()


def generate_ticket_summary(history, session_start, user_message):
    """
    Generates a 1-sentence summary from current session history only.
    """
    try:
        llm = ChatBedrock(
            model_id="us.anthropic.claude-haiku-4-5-20251001-v1:0",
            region_name="us-east-1",
            model_kwargs={"max_tokens": 60, "temperature": 0}
        )
        # Only use current session messages for the summary
        session_msgs = [
            m for m in history
            if m.get('ts', '') >= session_start and m.get('human')
        ]
        if not session_msgs:
            session_msgs = history[-4:] if len(history) >= 4 else history

        transcript = "\n".join(
            f"Employee: {m['human']}\nIT Bot: {m['ai']}"
            for m in session_msgs if m.get('human')
        )
        if not transcript:
            return user_message[:100]

        prompt = (
            "Based on this IT support chat, write a short 1-sentence ticket summary "
            "(max 80 chars) describing the employee's specific issue. "
            "Only output the summary, nothing else.\n\n"
            f"{transcript}"
        )
        response = llm.invoke([HumanMessage(content=prompt)])
        summary = response.content.strip().strip('"').strip("'")
        print(f"GENERATED SUMMARY: {summary}")
        return summary[:100] if summary else user_message[:100]
    except Exception as e:
        print(f"Summary generation error: {e}")
        return user_message[:100]


def build_response(intent_name, message, session_attrs=None, offer_ticket=False):
    if session_attrs is None:
        session_attrs = {}
    response = {
        "sessionState": {
            "dialogAction": {"type": "Close"},
            "intent": {"name": intent_name, "state": "Fulfilled"},
            "sessionAttributes": session_attrs
        },
        "messages": [{"contentType": "PlainText", "content": message}]
    }
    if offer_ticket:
        response["messages"].append({
            "contentType": "ImageResponseCard",
            "imageResponseCard": {
                "title": "Would you like me to submit a support ticket?",
                "buttons": [
                    {"text": "Yes, submit a ticket", "value": "yes create my ticket"},
                    {"text": "No, keep troubleshooting", "value": "no thanks"}
                ]
            }
        })
    return response


# ---------------------------------------------------------------------------
# Intent handlers
# ---------------------------------------------------------------------------

def handle_ticket_creation(event, user_id, intent_name, session_attrs):
    user_message = event.get('inputTranscript', '').lower().strip()

    if user_message in ('no thanks', 'no thank you', 'no', 'no, keep troubleshooting'):
        set_awaiting_ticket(user_id, False)
        return build_response(
            intent_name,
            "No problem! Let's keep at it. What happened when you tried those steps?",
            session_attrs
        )

    history = get_history(user_id)
    item = get_item(user_id)
    session_start = item.get('sessionStart', datetime.now().isoformat())

    skip_phrases = {
        'yes', 'no', 'no thanks', 'no thank you',
        'yes create my ticket', 'yes create the ticket',
        'create my ticket', 'create the ticket',
        'create a ticket', 'make a ticket', 'submit a ticket', 'ticket',
        'submit the ticket for me', 'submit the ticket',
        'i want you to submit a ticket', 'i want to submit a ticket',
        'i need to submit a ticket', 'i need a ticket',
        'no, keep troubleshooting', 'yes, submit a ticket',
        'i need help', 'help'
    }

    # Summary uses current session context only
    summary = generate_ticket_summary(history, session_start, user_message)

    # Transcript uses current session only so old unrelated chats stay out
    transcript_lines = []
    for msg in history:
        msg_ts = msg.get('ts', '')
        if not msg_ts or msg_ts < session_start:
            continue
        human_msg = msg.get('human', '')
        ai_msg = msg.get('ai', '')
        if human_msg and human_msg.lower().strip() not in skip_phrases:
            transcript_lines.append(f"Employee: {human_msg}")
        if ai_msg:
            ai_preview = ai_msg[:300] + "..." if len(ai_msg) > 300 else ai_msg
            transcript_lines.append(f"IT Bot: {ai_preview}")

    print(f"TICKET_TRANSCRIPT_LINES: {len(transcript_lines)} | SESSION_START: {session_start}")

    if transcript_lines:
        description = "Chat transcript:\n\n" + "\n".join(transcript_lines)
    else:
        description = f"Employee reported via IT chatbot: {summary}"

    print(f"CREATING JIRA TICKET: {summary} | REPORTER: {user_id}")
    ticket_key = create_jira_ticket(summary, description, reporter_email=user_id)

    if ticket_key:
        ticket_url = f"{JIRA_BASE_URL}/browse/{ticket_key}"
        message = (
            f"Done! Ticket {ticket_key} has been created. "
            f"The IT team will be in touch shortly. "
            f"Track it here: {ticket_url}"
        )
    else:
        message = (
            "I wasn't able to create the ticket automatically. "
            f"Please submit it manually: {JIRA_BASE_URL}/servicedesk/customer/portal/4"
        )

    # Append the ticket creation exchange to history FIRST, then reset.
    # This ensures the "Done! Ticket..." message stays in the OLD session
    # and doesn't bleed into the next session's ticket transcript.
    history.append({
        'human': user_message,
        'ai': message,
        'ts': datetime.now().isoformat()
    })
    save_history(user_id, history)
    reset_session(user_id)
    print("TICKET CREATION COMPLETE")
    return build_response(intent_name, message, session_attrs)


def handle_urgent_issue(event, session_attrs):
    intent_name = event.get('sessionState', {}).get('intent', {}).get('name', 'UrgentITIssueIntent')
    user_id = get_user_id(event)
    user_message = event.get('inputTranscript', '')

    get_or_create_session_start(user_id)

    if is_after_hours():
        message = (
            f"This sounds urgent. It's currently outside business hours, so please "
            f"call our RTS team directly at {RTS_PHONE}. "
            f"You can also submit a ticket so IT sees it first thing tomorrow:"
        )
    else:
        message = "This sounds like it needs direct IT attention. Would you like me to submit a support ticket for you?"

    set_awaiting_ticket(user_id, True)
    history = get_history(user_id)
    history.append({
        'human': user_message,
        'ai': message,
        'ts': datetime.now().isoformat()
    })
    save_history(user_id, history)
    print(f"URGENT ISSUE - user: {user_id}, after_hours: {is_after_hours()}")
    return build_response(intent_name, message, session_attrs, offer_ticket=True)


def handle_general_issue(event, session_attrs):
    intent_name = event.get('sessionState', {}).get('intent', {}).get('name', '')
    user_id = get_user_id(event)
    user_message = event.get('inputTranscript', 'I need help with an IT issue.')

    # Query the KB directly instead of relying on Lex QnAIntent session attributes
    qna_context = query_knowledge_base(user_message)

    print(f"USER_ID: {user_id} | MESSAGE: {user_message} | QNA: {bool(qna_context)}")

    history = get_history(user_id)
    troubleshoot_count = get_troubleshoot_count(user_id)

    # CRITICAL ORDER: session_start must be fetched from DynamoDB FIRST,
    # then current_ts is stamped so it is always >= session_start
    session_start = get_or_create_session_start(user_id)
    current_ts = datetime.now().isoformat()

    print(f"HISTORY_LENGTH: {len(history)} | TROUBLESHOOT_COUNT: {troubleshoot_count} | SESSION_START: {session_start}")

    llm = ChatBedrock(
        model_id="us.anthropic.claude-haiku-4-5-20251001-v1:0",
        region_name="us-east-1",
        model_kwargs={"max_tokens": 512, "temperature": 0.3}
    )

    base_system = f"""You are an IT support assistant for Broughton Partners.
Help employees troubleshoot technical issues step by step.
Be concise, professional, and friendly.

CURRENT TROUBLESHOOTING ROUND: {troubleshoot_count + 1}

RULES FOR ESCALATION:
- Rounds 1-2: Ask clarifying questions and provide specific troubleshooting steps. Do NOT offer a ticket yet.
- Round 3+: If the issue is still not resolved, you MAY offer a ticket.
- You may offer a ticket earlier ONLY if the issue is clearly unresolvable remotely (e.g. confirmed physical hardware failure).
- If the employee says "that didn't work", "still not working", "still can't connect" etc., that counts as a failed attempt and increments the round.
- Always acknowledge what they already tried before giving the next step.
- Never repeat steps the employee has already told you they tried.

TO OFFER A TICKET:
End your response with ONLY this exact token on its own line, with nothing after it: {TICKET_OFFER_PHRASE}
Do NOT write any version of "would you like me to create/submit a ticket" in your response text.
Do NOT include any portal links in your response.
The system handles the button automatically when it sees the token.

If you are NOT offering a ticket, do not include {TICKET_OFFER_PHRASE} at all."""

    if qna_context:
        system_content = f"""{base_system}

--- INTERNAL IT DOCUMENTATION ---
{qna_context}
--- END DOCUMENTATION ---

Use the above documentation as your primary source. Use general IT knowledge only to fill gaps."""
    else:
        system_content = base_system

    # Give Claude ALL history so it knows what the user has already dealt with,
    # even across sessions. This prevents Claude from asking the user to repeat
    # themselves about recurring issues. Session filtering only applies to tickets.
    messages = [SystemMessage(content=system_content)]
    for msg in history:
        if msg.get('human') and msg.get('ai'):
            messages.append(HumanMessage(content=msg['human']))
            messages.append(AIMessage(content=msg['ai']))
    messages.append(HumanMessage(content=user_message))

    print(f"CONTEXT_MSGS_TO_CLAUDE: {len(history)} history pairs + current message")
    print("CALLING BEDROCK...")
    response = llm.invoke(messages)
    raw_response = response.content
    print(f"BEDROCK RESPONSE: {raw_response[:200]}")

    # Check for the ticket offer token and cleanly strip it from the message
    offer_ticket = TICKET_OFFER_PHRASE in raw_response
    ai_response = raw_response.replace(TICKET_OFFER_PHRASE, "").strip()

    if offer_ticket:
        print("AWAITING TICKET FLAG SET - Claude could not resolve")
        set_awaiting_ticket(user_id, True)
        if is_after_hours():
            ai_response += (
                f"\n\nSince it's outside business hours, you can also "
                f"reach our RTS team at {RTS_PHONE}."
            )
    else:
        set_awaiting_ticket(user_id, False)

    increment_troubleshoot_count(user_id)
    history.append({
        'human': user_message,
        'ai': ai_response,
        'ts': current_ts
    })
    save_history(user_id, history)
    print("SAVED TO DYNAMODB")
    return build_response(intent_name, ai_response, session_attrs, offer_ticket=offer_ticket)


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

def lambda_handler(event, context):
    print(f"FULL EVENT: {event}")

    intent_name = event.get('sessionState', {}).get('intent', {}).get('name', '')
    session_attrs = event.get('sessionState', {}).get('sessionAttributes', {}) or {}

    user_id = get_user_id(event)
    awaiting_ticket = get_awaiting_ticket(user_id)

    print(f"INTENT: {intent_name} | AWAITING_TICKET: {awaiting_ticket}")

    if intent_name == 'CreateTicketIntent':
        return handle_ticket_creation(event, user_id, intent_name, session_attrs)

    if intent_name == 'UrgentITIssueIntent':
        return handle_urgent_issue(event, session_attrs)

    return handle_general_issue(event, session_attrs)
