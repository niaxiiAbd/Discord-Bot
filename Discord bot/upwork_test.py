import requests 
import json 
import sqlite3
import time 
import config  
from auth import AuthManager

auth_manager = AuthManager()
print("Fetching initial authentication tokens...")
auth_manager.refresh_tokens()

conn = sqlite3.connect('jobs.db')
conn.execute('''
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, 
        title TEXT, 
        description TEXT UNIQUE, 
        budget TEXT, 
        posted_time TEXT, 
        job_url TEXT UNIQUE,
        is_posted INTEGER
    )
''')

print("Starting to fetch 200 jobs...")
new_jobs_added = 0

# Use a standard session since we already have UC-validated cookies
session = requests.Session()
session.cookies.update(auth_manager.cookies)

for current_offset in range(0, 200, 10):
    print(f"Downloading jobs {current_offset + 1} to {current_offset + 10}...")
    
    GRAPHQL_QUERY = {
        "query": """
        query VisitorJobSearch($requestVariables: VisitorJobSearchV1Request!) {
          search {
            universalSearchNuxt {
              visitorJobSearchV1(request: $requestVariables) {
                results {
                  id title description
                  jobTile {
                    job { id ciphertext: cipherText jobType hourlyBudgetMax hourlyBudgetMin publishTime fixedPriceAmount { amount } }
                  }
                }
              }
            }
          }
        }
        """,
        "variables": {"requestVariables": {"userQuery": "seo", "sort": "relevance+desc", "paging": {"offset": current_offset, "count": 10}}}
    }

    try:
        current_headers = config.HEADERS.copy()
        current_headers['user-agent'] = auth_manager.user_agent # SYNC UA
        if auth_manager.auth_token:
            current_headers['authorization'] = f"Bearer {auth_manager.auth_token}"

        response = session.post(
            "https://www.upwork.com/api/graphql/v1?alias=visitorJobSearch", 
            headers=current_headers, 
            json=GRAPHQL_QUERY
        ) 
        
        if response.status_code == 200:
            data = response.json()
            jobs_list = data['data']['search']['universalSearchNuxt']['visitorJobSearchV1']['results']
            for job in jobs_list:
                job_url = budget = posted_time = "N/A"
                if job.get('jobTile') and job['jobTile'].get('job'):
                    ji = job['jobTile']['job']
                    job_url = f"https://www.upwork.com/jobs/{ji['ciphertext']}"
                    posted_time = ji.get('publishTime', 'N/A')
                    if ji.get('fixedPriceAmount'): budget = f"${ji['fixedPriceAmount']['amount']} Fixed"
                    elif ji.get('hourlyBudgetMax'): budget = f"${ji.get('hourlyBudgetMin',0)}-${ji['hourlyBudgetMax']} Hourly"
                
                cursor = conn.execute('''
                    INSERT OR IGNORE INTO jobs (id, title, description, budget, posted_time, job_url, is_posted) 
                    VALUES (?, ?, ?, ?, ?, ?, 1)
                ''', (job['id'], job['title'], job.get('description', ''), budget, posted_time, job_url))
                
                if cursor.rowcount > 0: new_jobs_added += 1
        else:
            print(f"Failed. Status: {response.status_code}")
            # If 403, we might need a fresh token immediately
            if response.status_code == 403:
                print("Access Denied. Cloudflare might have rotated challenges.")
            break 
    except Exception as e:
        print(f"Error: {e}")
        break 
    time.sleep(3) # Slightly longer delay to avoid detection

conn.commit()
conn.close()
print(f"Finished! Added {new_jobs_added} jobs.")
