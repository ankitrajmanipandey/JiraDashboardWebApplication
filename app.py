import sys
import requests
from requests.auth import HTTPBasicAuth
from flask import Flask, render_template, request, redirect, url_for, session, flash, abort
from datetime import datetime, timedelta, date, timezone
from flask_caching import Cache
from filelock import FileLock
import hashlib
import calendar
import logging
import os
import click
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
import re
from functools import wraps

from models import db, User
from flask_wtf.csrf import CSRFProtect


logger = logging.getLogger(__name__)

load_dotenv()

app = Flask(__name__)

# Security and Config
app.secret_key = os.environ.get('SECRET_KEY', os.urandom(24))
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///csm_dashboard.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db.init_app(app)
csrf = CSRFProtect(app)

# Session Security
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('FLASK_ENV') == 'production'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

# --- Caching Config ---
CACHE_TYPE = os.environ.get('CACHE_TYPE', 'FileSystemCache')
CACHE_DIR = os.environ.get('CACHE_DIR', 'flask_cache')
CACHE_DEFAULT_TIMEOUT = int(os.environ.get('CACHE_DEFAULT_TIMEOUT', 300)) # 5 minutes

cache = Cache(config={
    'CACHE_TYPE': CACHE_TYPE,
    'CACHE_DIR': CACHE_DIR,
    'CACHE_DEFAULT_TIMEOUT': CACHE_DEFAULT_TIMEOUT
})
cache.init_app(app)

@app.cli.command("create-admin")
@click.argument("username")
@click.argument("password")
@click.argument("email")
@click.argument("full_name")
def create_admin(username, password, email, full_name):
    """Create the initial administrator account."""
    with app.app_context():
        db.create_all()
        if User.query.filter_by(username=username).first():
            print(f"User {username} already exists.")
            return
        user = User(
            username=username,
            email=email,
            full_name=full_name,
            role='ADMIN',
            is_active=True
        )
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        print(f"Admin user {username} created successfully.")

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session or session.get('role') != 'ADMIN':
            abort(403)
        return f(*args, **kwargs)
    return decorated_function

@app.context_processor
def inject_user():
    user = None
    if 'user_id' in session:
        user = User.query.get(session['user_id'])
    return dict(current_user=user)


# --- Jira Config (for future flexibility, can be loaded from env/config) ---
JIRA_HOST = os.environ.get('JIRA_HOST')
JIRA_USERNAME = os.environ.get('JIRA_USERNAME')
JIRA_API_TOKEN = os.environ.get('JIRA_API_TOKEN')

# Performance configuration
ENABLE_TICKET_ENHANCEMENT = os.environ.get('ENABLE_TICKET_ENHANCEMENT', 'false').lower() == 'true'

# --- Dynamic JQL Queries Configuration from .env ---

PROJECTS = {'TC': 'TruCap+', 'TBR': 'TruBot'}
PERIODS = {'15': 'Last 15 days', '30': 'Last 30 days', '90': 'Last 90 days', 'custom': 'Custom Date Range'}

def get_filters(request, session):
    # Handle incoming GET parameters
    if 'project' in request.args:
        session['project'] = request.args.get('project')
    if 'period' in request.args:
        session['period'] = request.args.get('period')
    if 'start_date' in request.args:
        session['start_date'] = request.args.get('start_date')
    if 'end_date' in request.args:
        session['end_date'] = request.args.get('end_date')

    project = session.get('project', 'TC')
    if project not in PROJECTS:
        project = 'TC'
        
    period = session.get('period', '15')
    if period not in PERIODS:
        period = '15'
        
    start_date = session.get('start_date', '')
    end_date = session.get('end_date', '')
    
    return project, period, start_date, end_date

def generate_dynamic_jql(project, period, start_date_str, end_date_str):
    tz = app_timezone()
    now = datetime.now(tz)
    
    if period == 'custom' and start_date_str and end_date_str:
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
    else:
        days = int(period) if period in ['15', '30', '90'] else 15
        end_date = now.date()
        start_date = end_date - timedelta(days=days)
        
    # Exclusive upper bound
    end_exclusive = end_date + timedelta(days=1)
    
    jql = f'project = {project} AND created >= "{start_date.isoformat()}" AND created < "{end_exclusive.isoformat()}" ORDER BY created DESC'
    return jql, start_date, end_date


# --- Helper Functions ---
def get_customfield_value(field):
    if field is None:
        return ''
    
    # Handle complex JSON objects for Organization and Client Name
    if isinstance(field, list) and len(field) > 0:
        # Handle Organization field which is a list of objects
        if isinstance(field[0], dict) and 'name' in field[0]:
            return field[0]['name']
        return str(field)
    
    if isinstance(field, dict):
        # Handle Client Name field which is a dictionary with 'value' key
        if 'value' in field:
            return field['value']
        # Handle Organization field which might be a single object
        if 'name' in field:
            return field['name']
        if 'displayName' in field:
            return field['displayName']
        return str(field)
    
    if hasattr(field, 'displayName'):
        return field.displayName
    if hasattr(field, 'name'):
        return field.name
    if hasattr(field, 'emailAddress'):
        return field.emailAddress
    if hasattr(field, 'value'):
        return field.value
    
    return str(field)

def format_date(date_str):
    try:
        dt = datetime.strptime(date_str, '%Y-%m-%dT%H:%M:%S.%f%z')
        return dt.strftime('%Y-%m-%d %H:%M')
    except Exception:
        return date_str

def app_timezone():
    """Timezone used for fortnight boundaries and 'today'."""
    name = os.environ.get('APP_TIMEZONE', '').strip()
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            logger.warning("APP_TIMEZONE %s is unavailable; using the local timezone", name)
    return datetime.now().astimezone().tzinfo or timezone.utc

def fortnight_bounds(year, month, half):
    """Return the inclusive start and end dates of one fortnight.

    30- and 31-day months split on the 15th. February splits on the 14th
    so both halves stay inside the month, including leap years.
    """
    days = calendar.monthrange(year, month)[1]
    if days in (28, 29):
        if half == 1:
            return date(year, month, 1), date(year, month, 14)
        return date(year, month, 15), date(year, month, days)
    if half == 1:
        return date(year, month, 1), date(year, month, 15)
    return date(year, month, 16), date(year, month, days)

def fortnight_half_containing(day):
    first_start, first_end = fortnight_bounds(day.year, day.month, 1)
    if first_start <= day <= first_end:
        return 1
    return 2

def previous_fortnight(year, month, half):
    if half == 2:
        return year, month, 1
    if month == 1:
        return year - 1, 12, 2
    return year, month - 1, 2

def last_six_fortnights(today):
    """Six fortnight periods ending with the one that contains today, oldest first."""
    if isinstance(today, datetime):
        today = today.date()
    year, month = today.year, today.month
    half = fortnight_half_containing(today)
    periods = []
    for _ in range(6):
        periods.append(fortnight_bounds(year, month, half))
        year, month, half = previous_fortnight(year, month, half)
    periods.reverse()
    return periods

def format_fortnight_label(start, end):
    if start.year == end.year:
        return f"{start.strftime('%d %b')} – {end.strftime('%d %b %Y')}"
    return f"{start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}"

def parse_jira_created(value):
    """Parse a Jira created timestamp into an aware datetime."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    if len(text) >= 5 and text[-5] in '+-' and text[-3] != ':':
        text = text[:-2] + ':' + text[-2:]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed

def ticket_created_date(created_value, tz):
    parsed = parse_jira_created(created_value)
    if parsed is None:
        return None
    return parsed.astimezone(tz).date()

def count_issues_by_fortnight(issues, periods, today, tz):
    """Count each issue once, using its created date, through today only."""
    counts = [0] * len(periods)
    seen = set()
    for issue in issues or []:
        if 'Jira ID' in issue:
            issue_key = issue['Jira ID']
            created_value = issue.get('Raw Created')
        else:
            issue_key = issue.get('key') or issue.get('id')
            fields = issue.get('fields') or {}
            created_value = fields.get('created', issue.get('created'))
            
        if issue_key:
            if issue_key in seen:
                continue
            seen.add(issue_key)
            
        created_on = ticket_created_date(created_value, tz)
        if created_on is None or created_on > today:
            continue
        for index, (start, end) in enumerate(periods):
            window_end = end if end < today else today
            if start <= created_on <= window_end:
                counts[index] += 1
                break
    return counts

def project_key_from_jql(jql):
    match = re.search(r'project\s*=\s*"?([A-Za-z][A-Za-z0-9_]*)"?', jql or '', re.IGNORECASE)
    return match.group(1) if match else None

def is_trucap_dashboard(query_key, jql):
    project_key = project_key_from_jql(jql)
    if project_key and project_key.upper() == 'TC':
        return True
    return (query_key or '').lower().startswith('trucap')

def build_fortnight_jql(project_key, start, today):
    """Created-date window from the oldest fortnight through the end of today."""
    end_exclusive = today + timedelta(days=1)
    return (
        f'project = {project_key} AND created >= "{start.isoformat()}" '
        f'AND created < "{end_exclusive.isoformat()}" ORDER BY created ASC'
    )

def generate_summary_by_type(tickets, summary_type):
    """Generate summary based on the specified type (issue_type, client, priority, assignee) with status breakdown"""
    summary = {}
    total = 0
    all_statuses = set()  # Collect all unique statuses
    
    for ticket in tickets:
        status = ticket.get('Status', 'Unknown')
        all_statuses.add(status)
        
        if summary_type == 'issue_type':
            # Extract issue type from the ticket
            issue_type = ticket.get('Issue Type', 'Unknown')
            if issue_type not in summary:
                summary[issue_type] = {}
            summary[issue_type][status] = summary[issue_type].get(status, 0) + 1
        elif summary_type == 'client':
            # Extract client from the ticket
            client = ticket.get('Client Name', 'Unknown')
            if client not in summary:
                summary[client] = {}
            summary[client][status] = summary[client].get(status, 0) + 1
        elif summary_type == 'priority':
            # Extract priority from the ticket
            priority = ticket.get('Priority', 'Unknown')
            if priority not in summary:
                summary[priority] = {}
            summary[priority][status] = summary[priority].get(status, 0) + 1
        elif summary_type == 'assignee':
            # Extract assignee from the ticket
            assignee = ticket.get('Assignee', 'Unassigned')
            if assignee not in summary:
                summary[assignee] = {}
            summary[assignee][status] = summary[assignee].get(status, 0) + 1
        total += 1
    
    # Calculate totals for each category and status
    category_totals = {}
    status_totals = {}
    grand_total = 0
    
    for category, status_counts in summary.items():
        category_total = sum(status_counts.values())
        category_totals[category] = category_total
        grand_total += category_total
        
        for status, count in status_counts.items():
            status_totals[status] = status_totals.get(status, 0) + count
    
    return summary, total, sorted(list(all_statuses)), category_totals, status_totals, grand_total

def get_cache_key(jql_query, query_key=None, max_results=None, is_fortnight=False):
    """Generate a unique cache key for a given Jira query."""
    key_base = f"{jql_query}_{query_key}_{max_results}_{is_fortnight}"
    return "jira_" + hashlib.md5(key_base.encode('utf-8')).hexdigest()

def get_cached_jira_data(jql_query, query_key=None, max_results=None, is_fortnight=False, force_refresh=False):
    """Centralized service to fetch and cache Jira data."""
    cache_key = get_cache_key(jql_query, query_key, max_results, is_fortnight)
    
    if not force_refresh:
        cached_data = cache.get(cache_key)
        if cached_data is not None:
            logger.info(f"Cache hit for {cache_key}")
            return cached_data, None
            
    logger.info(f"Cache miss for {cache_key}. Fetching from Jira...")
    
    # Use filelock to prevent dogpiling (simultaneous API calls for same uncached query)
    if CACHE_TYPE == 'FileSystemCache':
        os.makedirs(CACHE_DIR, exist_ok=True)
        lock_path = os.path.join(CACHE_DIR, f"{cache_key}.lock")
        lock = FileLock(lock_path, timeout=60)
    else:
        # Dummy lock for other backends
        from contextlib import nullcontext
        lock = nullcontext()
        
    try:
        with lock:
            # Check cache again inside the lock
            if not force_refresh:
                cached_data = cache.get(cache_key)
                if cached_data is not None:
                    logger.info(f"Cache hit after acquiring lock for {cache_key}")
                    return cached_data, None
            
            # Fetch data
            if is_fortnight:
                data, error = fetch_issue_created_fields(jql_query)
            else:
                data, error = fetch_jira_tickets(jql_query, query_key, max_results)
                
            # Cache valid responses
            if error is None:
                cache.set(cache_key, data)
                
            return data, error
    except Exception as e:
        logger.exception(f"Error in centralized Jira fetch for {cache_key}: {e}")
        # Fallback to direct fetch on lock/cache failure
        if is_fortnight:
            return fetch_issue_created_fields(jql_query)
        return fetch_jira_tickets(jql_query, query_key, max_results)

def fetch_jira_tickets(jql_query, query_key, max_results=None):
    """Fetch tickets for a JQL query, including status, type, client, and priority."""
    print(f"Fetching tickets for query: {jql_query}")

    search_fields = [
        "summary",
        "status",
        "issuetype",
        "priority",
        "assignee",
        "reporter",
        "created",
        "updated",
        "customfield_11301",
        "customfield_11600",
        "customfield_10002",
        "customfield_10200",
        "timespent",
    ]

    try:
        url = f"{JIRA_HOST}/rest/api/3/search/jql"
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        issues = []
        next_page_token = None
        page_size = max_results if max_results else 100

        while True:
            body = {
                "jql": jql_query,
                "maxResults": page_size,
                "fields": search_fields,
            }
            if next_page_token:
                body["nextPageToken"] = next_page_token

            response = requests.post(
                url,
                json=body,
                headers=headers,
                auth=HTTPBasicAuth(JIRA_USERNAME, JIRA_API_TOKEN),
            )
            print(f"Response status: {response.status_code}")

            if response.status_code != 200:
                error_msg = f"Failed to fetch tickets: {response.status_code} {response.text}"
                print(error_msg)
                return [], error_msg

            data = response.json()
            page_issues = data.get("issues", [])
            issues.extend(page_issues)
            print(f"Fetched {len(page_issues)} issues (running total {len(issues)})")

            next_page_token = data.get("nextPageToken")
            if data.get("isLast", True) or not next_page_token:
                break
            if max_results and len(issues) >= max_results:
                issues = issues[:max_results]
                break

        tickets = process_jira_response({"issues": issues}, query_key)
        return tickets, None

    except Exception as e:
        error_msg = f"Error fetching tickets: {e}"
        print(error_msg)
        return [], error_msg

def fetch_issue_created_fields(jql_query):
    """Page through Jira and return issue keys plus created timestamps only."""
    print(f"Fetching created dates for fortnight trend: {jql_query}")
    url = f"{JIRA_HOST}/rest/api/3/search/jql"
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    issues = []
    seen = set()
    next_page_token = None

    try:
        while True:
            body = {
                "jql": jql_query,
                "maxResults": 100,
                "fields": ["created"],
            }
            if next_page_token:
                body["nextPageToken"] = next_page_token

            response = requests.post(
                url,
                json=body,
                headers=headers,
                auth=HTTPBasicAuth(JIRA_USERNAME, JIRA_API_TOKEN),
            )
            if response.status_code != 200:
                error_msg = f"Failed to fetch fortnight trend: {response.status_code} {response.text[:500]}"
                logger.error(error_msg)
                print(error_msg)
                return [], error_msg

            data = response.json()
            for issue in data.get("issues", []):
                issue_key = issue.get("key")
                if issue_key:
                    if issue_key in seen:
                        continue
                    seen.add(issue_key)
                issues.append(issue)

            next_page_token = data.get("nextPageToken")
            if data.get("isLast", True) or not next_page_token:
                break

        print(f"Fortnight trend received {len(issues)} unique issues")
        return issues, None
    except Exception as e:
        error_msg = f"Error fetching fortnight trend: {e}"
        logger.exception(error_msg)
        print(error_msg)
        return [], error_msg

def build_fortnight_trend(project_key, today=None, tz=None, issues=None):
    """Build labels and counts for the last six fortnights.

    Pass issues to aggregate local data. Otherwise one paginated Jira search
    loads created dates for the TruCap+ project.
    """
    tz = tz or app_timezone()
    if today is None:
        today = datetime.now(tz).date()
    elif isinstance(today, datetime):
        today = today.astimezone(tz).date() if today.tzinfo else today.date()

    periods = last_six_fortnights(today)
    error = None
    jql = build_fortnight_jql(project_key, periods[0][0], today)
    if issues is None:
        issues, error = get_cached_jira_data(jql, is_fortnight=True)

    counts = count_issues_by_fortnight(issues, periods, today, tz)
    return {
        "labels": [format_fortnight_label(start, end) for start, end in periods],
        "counts": counts,
        "error": error,
        "jql": jql,
    }

def process_jira_response(data, query_key):
    """Process the Jira API response and extract ticket data."""
    tickets = []
    
    # Handle different response formats
    issues = []
    if 'issues' in data:
        # Standard search API response
        issues = data.get('issues', [])
    elif 'sections' in data:
        # Issue picker API response
        for section in data.get('sections', []):
            if 'issues' in section:
                issues.extend(section['issues'])
    
    for issue in issues:
        # Handle both full issue objects and summary objects
        if 'fields' in issue:
            # Full issue object from search API
            fields = issue['fields']
            status_field = fields.get('status', {})
            status_category = status_field.get('statusCategory', {}).get('name', '')
            
            # Extract issue type
            issue_type_field = fields.get('issuetype', {})
            issue_type = issue_type_field.get('name', 'Unknown') if issue_type_field else 'Unknown'
            
            # Extract priority
            priority_field = fields.get('priority', {})
            priority = priority_field.get('name', 'None') if priority_field else 'None'
            
            # Extract client name using different custom field IDs based on query
            if 'TRUBOT' in query_key.upper() or 'TBR' in query_key.upper():
                client_name = get_customfield_value(fields.get('customfield_11600'))
            else:
                client_name = get_customfield_value(fields.get('customfield_11301'))
            if not client_name:
                client_name = 'Unknown'
            
            # Extract organization using correct custom field ID
            organization = get_customfield_value(fields.get('customfield_10002'))
            
            # Extract assignee
            assignee_field = fields.get('assignee', {})
            assignee = assignee_field.get('displayName', 'Unassigned') if assignee_field else 'Unassigned'
            
            ticket = {
                'Jira ID': issue['key'],
                'Description': fields.get('summary', ''),
                'Reporter': get_customfield_value(fields.get('reporter')),
                'Assignee': assignee,
                'Created': format_date(fields.get('created', '')),
                'Raw Created': fields.get('created', ''),
                'Updated': format_date(fields.get('updated', '')),
                'Status': status_field.get('name', ''),
                'Status Category': status_category,
                'TFS ID': get_customfield_value(fields.get('customfield_10200')),
                'Organization': organization,
                'Issue Type': issue_type,
                'Priority': priority,
                'Client Name': client_name,
                'Time Spent': fields.get('timespent', 0)
            }
        else:
            # Summary object from issue picker API
            ticket = {
                'Jira ID': issue.get('key', ''),
                'Description': issue.get('summaryText', ''),
                'Reporter': issue.get('reporter', 'Unknown'),
                'Assignee': issue.get('assignee', 'Unassigned'),
                'Created': format_date(issue.get('created', '')),
                'Raw Created': issue.get('created', ''),
                'Updated': format_date(issue.get('updated', '')),
                'Status': issue.get('status', 'Unknown'),
                'Status Category': issue.get('statusCategory', ''),
                'TFS ID': issue.get('tfsId', ''),
                'Organization': issue.get('organization', ''),
                'Issue Type': issue.get('issueType', 'Unknown'),
                'Priority': issue.get('priority', 'None'),
                'Client Name': issue.get('clientName', 'Unknown'),
                'Time Spent': issue.get('timeSpent', 0)
            }
        
        tickets.append(ticket)
    
    return tickets

def enhance_issue_picker_results(tickets, query_key):
    """Enhance issue picker results by fetching detailed information for each issue."""
    print(f"Enhancing {len(tickets)} tickets with detailed information...")
    
    # For now, let's use the basic information from issue picker to avoid multiple API calls
    # This will make the response much faster while still providing essential data
    enhanced_tickets = []
    
    for ticket in tickets:
        if ticket.get('Jira ID'):
            # Use the basic information from issue picker and enhance only essential fields
            enhanced_ticket = {
                'Jira ID': ticket.get('Jira ID', ''),
                'Description': ticket.get('Description', ''),
                'Reporter': ticket.get('Reporter', 'Unknown'),
                'Assignee': ticket.get('Assignee', 'Unassigned'),
                'Created': ticket.get('Created', ''),
                'Updated': ticket.get('Updated', ''),
                'Status': ticket.get('Status', 'Unknown'),
                'Status Category': ticket.get('Status Category', ''),
                'TFS ID': ticket.get('TFS ID', ''),
                'Organization': ticket.get('Organization', ''),
                'Issue Type': ticket.get('Issue Type', 'Unknown'),
                'Priority': ticket.get('Priority', 'None'),
                'Client Name': ticket.get('Client Name', 'Unknown'),
                'Time Spent': ticket.get('Time Spent', 0)
            }
            enhanced_tickets.append(enhanced_ticket)
        else:
            enhanced_tickets.append(ticket)
    
    print(f"Enhanced {len(enhanced_tickets)} tickets successfully")
    return enhanced_tickets

def test_jira_connection():
    """Test Jira connection and available endpoints."""
    print(f"Testing Jira connection to: {JIRA_HOST}")
    print(f"Username: {JIRA_USERNAME}")
    print(f"API Token: {'*' * len(JIRA_API_TOKEN) if JIRA_API_TOKEN else 'NOT SET'}")
    
    # Test basic connectivity
    try:
        # Test server info endpoint
        server_info_url = f"{JIRA_HOST}/rest/api/2/serverInfo"
        response = requests.get(server_info_url, auth=HTTPBasicAuth(JIRA_USERNAME, JIRA_API_TOKEN))
        print(f"Server info endpoint status: {response.status_code}")
        if response.status_code == 200:
            server_info = response.json()
            print(f"Jira version: {server_info.get('versionNumbers', 'Unknown')}")
            print(f"Server title: {server_info.get('serverTitle', 'Unknown')}")
        
        # Test search endpoint availability
        search_endpoints = [
            f"{JIRA_HOST}/rest/api/2/search",
            f"{JIRA_HOST}/rest/api/3/search",
            f"{JIRA_HOST}/rest/api/2/issue/picker"
        ]
        
        for endpoint in search_endpoints:
            try:
                response = requests.get(endpoint, auth=HTTPBasicAuth(JIRA_USERNAME, JIRA_API_TOKEN))
                print(f"Endpoint {endpoint}: {response.status_code}")
            except Exception as e:
                print(f"Endpoint {endpoint}: Error - {e}")
        
        # Test a simple search query
        print("\n--- Testing Simple Search Query ---")
        test_jql = "project = TC ORDER BY created DESC"
        print(f"Testing JQL: {test_jql}")
        
        # Try the old API first
        try:
            search_url = f"{JIRA_HOST}/rest/api/2/search"
            params = {"jql": test_jql, "maxResults": 1}
            response = requests.get(search_url, params=params, auth=HTTPBasicAuth(JIRA_USERNAME, JIRA_API_TOKEN))
            print(f"Simple search test status: {response.status_code}")
            if response.status_code == 200:
                data = response.json()
                print(f"Found {data.get('total', 0)} issues")
                if data.get('issues'):
                    print(f"First issue key: {data['issues'][0]['key']}")
            else:
                print(f"Search failed: {response.text}")
        except Exception as e:
            print(f"Search test error: {e}")
                
    except Exception as e:
        print(f"Connection test failed: {e}")



def calculate_management_kpis(tickets):
    kpis = {
        'total': len(tickets),
        'open': 0,
        'in_progress': 0,
        'resolved': 0,
        'high_priority': 0
    }
    
    resolved_statuses = {'closed', 'fulfilled', 'canceled', 'resolved', 'done'}
    in_progress_statuses = {'in progress', 'pending pe', 'pending other team', 'working'}
    high_priority_values = {'1', '2', 'high', 'critical', 'highest', 'priority 1', 'priority 2'}
    
    for ticket in tickets:
        status = ticket.get('Status', '').lower()
        priority = str(ticket.get('Priority', '')).lower()
        
        if status in resolved_statuses:
            kpis['resolved'] += 1
        else:
            kpis['open'] += 1
            if status in in_progress_statuses:
                kpis['in_progress'] += 1
                
        if priority in high_priority_values:
            kpis['high_priority'] += 1
            
    return kpis

def generate_chart_data(tickets, calc_start, calc_end):
    charts = {
        'status': {},
        'priority': {},
        'issue_type': {},
        'client': {},
        'assignee': {},
        'trend': {'labels': [], 'counts': []}
    }
    
    # Distributions
    for ticket in tickets:
        status = ticket.get('Status', 'Unknown')
        priority = ticket.get('Priority', 'None')
        issue_type = ticket.get('Issue Type', 'Unknown')
        client = ticket.get('Client Name', 'Unknown')
        assignee = ticket.get('Assignee', 'Unassigned')
        
        charts['status'][status] = charts['status'].get(status, 0) + 1
        charts['priority'][priority] = charts['priority'].get(priority, 0) + 1
        charts['issue_type'][issue_type] = charts['issue_type'].get(issue_type, 0) + 1
        charts['client'][client] = charts['client'].get(client, 0) + 1
        charts['assignee'][assignee] = charts['assignee'].get(assignee, 0) + 1

    # Client-wise logic: top N and Others
    sorted_clients = sorted(charts['client'].items(), key=lambda x: x[1], reverse=True)
    if len(sorted_clients) > 10:
        top_clients = dict(sorted_clients[:10])
        top_clients['Others'] = sum(v for k, v in sorted_clients[10:])
        charts['client'] = top_clients

    # Trend logic
    tz = app_timezone()
    delta = calc_end - calc_start
    days = delta.days
    
    trend_dict = {}
    
    if days <= 45:
        # Group by day
        for ticket in tickets:
            created = ticket_created_date(ticket.get('Raw Created'), tz)
            if created and calc_start <= created <= calc_end:
                date_str = created.strftime('%Y-%m-%d')
                trend_dict[date_str] = trend_dict.get(date_str, 0) + 1
                
        curr = calc_start
        while curr <= calc_end:
            d_str = curr.strftime('%Y-%m-%d')
            charts['trend']['labels'].append(curr.strftime('%d %b'))
            charts['trend']['counts'].append(trend_dict.get(d_str, 0))
            curr += timedelta(days=1)
    elif days <= 90:
        # Group by fortnight (14 days)
        for ticket in tickets:
            created = ticket_created_date(ticket.get('Raw Created'), tz)
            if created and calc_start <= created <= calc_end:
                delta_days = (created - calc_start).days
                fortnight_idx = delta_days // 14
                trend_dict[fortnight_idx] = trend_dict.get(fortnight_idx, 0) + 1
        
        curr = calc_start
        idx = 0
        while curr <= calc_end:
            nxt = min(curr + timedelta(days=13), calc_end)
            label = f"{curr.strftime('%d %b')} - {nxt.strftime('%d %b')}"
            charts['trend']['labels'].append(label)
            charts['trend']['counts'].append(trend_dict.get(idx, 0))
            curr += timedelta(days=14)
            idx += 1
    else:
        # Group by month
        for ticket in tickets:
            created = ticket_created_date(ticket.get('Raw Created'), tz)
            if created and calc_start <= created <= calc_end:
                date_str = created.strftime('%Y-%m')
                trend_dict[date_str] = trend_dict.get(date_str, 0) + 1
        
        curr = calc_start.replace(day=1)
        while curr <= calc_end:
            d_str = curr.strftime('%Y-%m')
            if d_str not in charts['trend']['labels']:
                charts['trend']['labels'].append(curr.strftime('%b %Y'))
                charts['trend']['counts'].append(trend_dict.get(d_str, 0))
            nxt = curr + timedelta(days=32)
            curr = nxt.replace(day=1)

    return charts

@app.route('/')
def index():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        
        user = User.query.filter_by(username=username).first()
        if user and user.check_password(password):
            if not user.is_active:
                error = 'Your account is inactive. Please contact an administrator.'
                return render_template('login.html', error=error)
                
            session.clear() # Prevent session fixation
            session['user_id'] = user.id
            session['username'] = user.username
            session['role'] = user.role
            
            user.last_login_date = datetime.utcnow()
            db.session.commit()
            
            return redirect(url_for('dashboard'))
        else:
            error = 'Invalid credentials. Please try again.'
            return render_template('login.html', error=error)
    return render_template('login.html')

@app.route('/dashboard')
@login_required
def dashboard():
    
    project, period, start_date, end_date = get_filters(request, session)
    return redirect(url_for('tile_details', query_key=project))

@app.route('/tile/<query_key>')
@login_required
def tile_details(query_key):
    
    # query_key is now treated as project
    if 'project' not in request.args and request.args.get('summary_type') is None and request.args.get('refresh') is None:
        session['project'] = query_key
    
    project, period, start_date, end_date = get_filters(request, session)
    
    # If URL project doesn't match session, redirect to ensure consistency
    if query_key != project:
        return redirect(url_for('tile_details', query_key=project))
        
    jql_query, calc_start, calc_end = generate_dynamic_jql(project, period, start_date, end_date)
    
    force_refresh = request.args.get('refresh', 'false').lower() == 'true'
    
    # Use centralized caching service
    tickets, error = get_cached_jira_data(jql_query, project, force_refresh=force_refresh)
    if error:
        print(f"Error fetching tickets for {query_key}: {error}")
        if not tickets:
            tickets = []
    
    # Get summary type from query parameter (default to 'status')
    summary_type = request.args.get('summary_type', 'status')
    selected_value = request.args.get('value')
    status_filter = request.args.get('status_filter')
    
    # Initialize variables
    summary_data = {}
    total_tickets = 0
    all_statuses = []
    
    # Generate appropriate summary based on type
    if summary_type == 'status':
        # Original status summary
        status_summary = {}
        all_statuses = set()
        for ticket in tickets:
            status = ticket.get('Status', 'Unknown')
            status_summary[status] = status_summary.get(status, 0) + 1
            all_statuses.add(status)
        summary_data = status_summary
        total_tickets = len(tickets)
        all_statuses = sorted(list(all_statuses))
        # For status summary, category_totals and status_totals are the same
        category_totals = status_summary
        status_totals = status_summary
        grand_total = total_tickets
    else:
        # New summary types
        summary_data, total_tickets, all_statuses, category_totals, status_totals, grand_total = generate_summary_by_type(tickets, summary_type)
    
    # Ensure all_statuses is always defined
    if 'all_statuses' not in locals():
        all_statuses = []

    kpis = calculate_management_kpis(tickets)
    chart_data = generate_chart_data(tickets, calc_start, calc_end)

    return render_template(
        'tile_details.html',
        username=session['username'],
        title=f"{PROJECTS[project]} Dashboard",
        description=f"Tickets for {PROJECTS[project]} ({'Custom Date Range' if period == 'custom' else PERIODS[period]})",
        tickets=None,  # Don't show tickets on summary page
        error=error,
        total_tickets=total_tickets,
        summary_data=summary_data,
        summary_type=summary_type,
        selected_value=selected_value,
        status_filter=status_filter,
        all_statuses=all_statuses, # Pass all_statuses to the template
        category_totals=category_totals,
        status_totals=status_totals,
        grand_total=grand_total,
        kpis=kpis,
        chart_data=chart_data,
        projects=PROJECTS,
        periods=PERIODS,
        selected_project=project,
        selected_period=period,
        start_date=start_date,
        end_date=end_date,
        calc_start=calc_start,
        calc_end=calc_end,
        refresh_time=datetime.now(app_timezone()).strftime('%Y-%m-%d %H:%M')
    )

@app.route('/tile/<query_key>/tickets')
@login_required
def tile_tickets(query_key):
        
    project, period, start_date, end_date = get_filters(request, session)
    if query_key != project:
        return redirect(url_for('tile_tickets', query_key=project, **request.args))
        
    jql_query, calc_start, calc_end = generate_dynamic_jql(project, period, start_date, end_date)
    
    force_refresh = request.args.get('refresh', 'false').lower() == 'true'
    
    # Use centralized caching service
    tickets, error = get_cached_jira_data(jql_query, project, force_refresh=force_refresh)
    if error:
        print(f"Error fetching tickets for {query_key}: {error}")
        if not tickets:
            tickets = []
    
    # Get filter parameters
    summary_type = request.args.get('summary_type', 'status')
    selected_value = request.args.get('value')
    status_filter = request.args.get('status_filter')
    kpi_filter = request.args.get('kpi')
    
    # Filter tickets based on parameters
    filtered_tickets = []
    page_title = "Tickets"
    
    if kpi_filter:
        resolved_statuses = {'closed', 'fulfilled', 'canceled', 'resolved', 'done'}
        in_progress_statuses = {'in progress', 'pending pe', 'pending other team', 'working'}
        high_priority_values = {'1', '2', 'high', 'critical', 'highest', 'priority 1', 'priority 2'}

        if kpi_filter == 'open':
            filtered_tickets = [t for t in tickets if t.get('Status', '').lower() not in resolved_statuses]
            page_title = "Open Tickets"
        elif kpi_filter == 'in_progress':
            filtered_tickets = [t for t in tickets if t.get('Status', '').lower() in in_progress_statuses]
            page_title = "In Progress Tickets"
        elif kpi_filter == 'resolved':
            filtered_tickets = [t for t in tickets if t.get('Status', '').lower() in resolved_statuses]
            page_title = "Resolved / Closed Tickets"
        elif kpi_filter == 'high_priority':
            filtered_tickets = [t for t in tickets if str(t.get('Priority', '')).lower() in high_priority_values]
            page_title = "High Priority Tickets"
        elif kpi_filter == 'total':
            filtered_tickets = list(tickets)
            page_title = "Total Tickets"
            
    elif selected_value:
        if summary_type == 'status':
            filtered_tickets = [t for t in tickets if t.get('Status', 'Unknown') == selected_value]
        elif summary_type == 'issue_type':
            filtered_tickets = [t for t in tickets if t.get('Issue Type', 'Unknown') == selected_value]
        elif summary_type == 'client':
            filtered_tickets = [t for t in tickets if t.get('Client Name', 'Unknown') == selected_value]
        elif summary_type == 'priority':
            filtered_tickets = [t for t in tickets if t.get('Priority', 'Unknown') == selected_value]
        elif summary_type == 'assignee':
            filtered_tickets = [t for t in tickets if t.get('Assignee', 'Unassigned') == selected_value]
        
        # Additional status filter if provided
        if status_filter:
            filtered_tickets = [t for t in filtered_tickets if t.get('Status', 'Unknown') == status_filter]
            
        page_title = f"{selected_value}"
        if status_filter:
            page_title += f" - {status_filter}"
        page_title += f" ({summary_type.replace('_', ' ').title()})"
    else:
        filtered_tickets = list(tickets)
    
    return render_template(
        'tile_tickets.html',
        username=session['username'],
        title=page_title,
        description=f"Tickets for {PROJECTS[project]} ({'Custom Date Range' if period == 'custom' else PERIODS[period]})",
        tickets=filtered_tickets,
        error=error,
        summary_type=summary_type,
        selected_value=selected_value,
        status_filter=status_filter,
        query_key=query_key,
        JIRA_HOST=JIRA_HOST,
        projects=PROJECTS,
        periods=PERIODS,
        selected_project=project,
        selected_period=period,
        start_date=start_date,
        end_date=end_date,
        calc_start=calc_start,
        calc_end=calc_end
    )

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))



@app.route('/users')
@admin_required
def manage_users():
    users = User.query.all()
    return render_template('users.html', users=users)

@app.route('/users/add', methods=['GET', 'POST'])
@admin_required
def add_user():
    if request.method == 'POST':
        username = request.form.get('username')
        full_name = request.form.get('full_name')
        email = request.form.get('email')
        password = request.form.get('password')
        role = request.form.get('role')
        
        if User.query.filter_by(username=username).first():
            flash('Username already exists.', 'error')
            return redirect(url_for('add_user'))
            
        user = User(
            username=username,
            full_name=full_name,
            email=email,
            role=role
        )
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        flash('User created successfully.', 'success')
        return redirect(url_for('manage_users'))
    return render_template('user_form.html', action='Add')

@app.route('/users/edit/<int:user_id>', methods=['GET', 'POST'])
@admin_required
def edit_user(user_id):
    user = User.query.get_or_404(user_id)
    if request.method == 'POST':
        user.full_name = request.form.get('full_name')
        user.email = request.form.get('email')
        user.role = request.form.get('role')
        if request.form.get('password'):
            user.set_password(request.form.get('password'))
            
        is_active = request.form.get('is_active') == 'on'
        
        # Prevent deactivating last admin
        if not is_active and user.role == 'ADMIN':
            admin_count = User.query.filter_by(role='ADMIN', is_active=True).count()
            if admin_count <= 1 and user.is_active:
                flash('Cannot deactivate the last active administrator.', 'error')
                return redirect(url_for('edit_user', user_id=user.id))
                
        # Prevent removing admin role from last admin
        if user.role != 'ADMIN' and getattr(user, '_original_role', user.role) == 'ADMIN':
             admin_count = User.query.filter_by(role='ADMIN', is_active=True).count()
             if admin_count <= 1:
                flash('Cannot change the role of the last active administrator.', 'error')
                return redirect(url_for('edit_user', user_id=user.id))
        
        user.is_active = is_active
        db.session.commit()
        flash('User updated successfully.', 'success')
        return redirect(url_for('manage_users'))
        
    setattr(user, '_original_role', user.role)
    return render_template('user_form.html', action='Edit', user=user)

if __name__ == '__main__':
    app.run(debug=False) 