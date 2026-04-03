# IT Support AI Chatbot

A production-grade conversational AI assistant deployed for a 150+ employee organization at Broughton Partners. Employees interact through a web chat interface to troubleshoot IT issues, get answers from internal documentation, and escalate to the IT team via automated Jira tickets — all authenticated through their existing Google accounts.

---

## Stack

| Component | Service |
|---|---|
| Frontend | Lex Web UI (CloudFormation) |
| Intent Classification | Amazon Lex V2 |
| Backend Logic | AWS Lambda (Python) |
| LLM | Claude Haiku via Amazon Bedrock |
| LLM Orchestration | LangChain |
| Knowledge Base | Amazon Bedrock Knowledge Base + S3 |
| Session Memory | Amazon DynamoDB |
| Authentication | Amazon Cognito + Google SSO |
| Ticket System | Jira REST API |
| Secrets | AWS Secrets Manager |
| Observability | Amazon CloudWatch |
| Infrastructure | AWS CloudFormation |
| CI/CD | GitHub Actions |

---

## Architecture
```
User (Google SSO via Cognito)
        |
   Lex Web UI
        |
   Amazon Lex V2  -->  Intent Routing
        |
   AWS Lambda (ITChatbotMemoryHandler)
        |
   +------------------+------------------+
   |                  |                  |
Bedrock KB        DynamoDB           Jira API
(RAG over       (Session Memory,    (Ticket Creation
 S3 Docs)        History, State)     via REST API)
   |
Claude Haiku (LangChain + Bedrock)
```

---

## How It Works

### Authentication
Every request carries a JWT from Cognito. Lambda decodes it on each invocation to extract the employee's email address, which is used as the DynamoDB session key and stamped on every Jira ticket so IT always knows who submitted the request.

### Intent Routing
Lex V2 classifies each message into one of three intents before Lambda is invoked:

| Intent | Behavior |
|---|---|
| `FallbackIntent` | General troubleshooting — Claude handles it |
| `UrgentITIssueIntent` | Immediate escalation with ticket offer |
| `CreateTicketIntent` | User explicitly requesting a ticket |

### RAG Troubleshooting
Claude Haiku is called via LangChain with two inputs: the session conversation history and retrieved context from the Bedrock Knowledge Base. The knowledge base indexes internal IT documentation stored in S3 — SOPs, Wi-Fi guides, vendor policies, and more. Claude uses this as its primary source before falling back to general IT knowledge.

### Session Memory
Conversation history is stored in DynamoDB keyed by the user's email. Each message is timestamped, and a `sessionStart` field marks when the current troubleshooting session began. Only messages from the current session are passed to Claude as context, keeping responses accurate and preventing confusion from previous conversations. When a ticket is created, session state resets cleanly for the next issue.

### Escalation Logic
Claude is instructed to troubleshoot for at least two rounds before escalating. When it determines the issue cannot be resolved remotely, it outputs a private internal token (`OFFER_TICKET_NOW`) rather than writing "would you like to submit a ticket?" as text. Lambda detects this token, strips it from the response, and returns a response card button to the UI instead. This guarantees the button always appears consistently rather than relying on fragile text matching.

A `troubleshootCount` field in DynamoDB tracks rounds within the session. Claude is told the current round number in its system prompt so it can make informed decisions about when to escalate.

### After-Hours Detection
Lambda checks the current time in the America/Chicago timezone. Outside Mon–Fri 8am–5pm, any escalation response appends the RTS on-call phone number alongside the ticket offer.

### Ticket Creation
When a ticket is created:
1. A dedicated Bedrock call generates a clean one-sentence summary from the session transcript rather than using the employee's raw last message
2. The Jira ticket is created via the REST API with the employee's email in the description header, the AI-generated summary as the title, and the session chat transcript as the body
3. The confirmation message links directly to `/browse/{ticket_key}` rather than the generic portal
4. Session counters reset and a new `sessionStart` is written so the next conversation is isolated

---

## CI/CD

Lambda is deployed automatically on every push to `main` via GitHub Actions. No manual zip uploads or console deployments.
```yaml
on:
  push:
    branches: [main]
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v3
      - name: Zip Lambda
        run: zip -r lambda.zip lambda_function.py
      - name: Deploy to Lambda
        run: |
          aws lambda update-function-code \
            --function-name ITChatbotMemoryHandler \
            --zip-file fileb://lambda.zip
        env:
          AWS_ACCESS_KEY_ID: ${{ secrets.AWS_ACCESS_KEY_ID }}
          AWS_SECRET_ACCESS_KEY: ${{ secrets.AWS_SECRET_ACCESS_KEY }}
          AWS_DEFAULT_REGION: us-east-1
```

CloudWatch logs every Lambda invocation including intent, user ID, troubleshoot count, session state, Bedrock response preview, and ticket creation events.

---

## Outcomes

- 30% improvement in IT support efficiency
- Reduced repetitive ticket volume through self-service troubleshooting
- Full audit trail of every support interaction across DynamoDB and Jira
- Zero credential exposure — all secrets stored in AWS Secrets Manager

---

## Planned

- Slack integration with Slack OAuth and request signature verification
- Okta SSO support alongside existing Google SSO
- Automation triggers for common IT workflows
- Privacy guardrails on Bedrock to prevent sensitive data exposure
- Expanded knowledge base with additional internal documentation
