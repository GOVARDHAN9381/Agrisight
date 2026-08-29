import time
import json
import urllib.request
import urllib.error

VECTOR_SERVER = "http://127.0.0.1:8002/retrieve"
TRACE_SERVICE = "http://127.0.0.1:8003/trace"
EXPORT_ENDPOINT = "http://127.0.0.1:8003/export-traces?scrub_level=redact"

queries = [
    "Why are my rice leaves turning yellow?",
    "How to treat tomato late blight?",
    "What N-P-K fertilizer ratio for rice?",
    "When should I irrigate rice during tillering?",
    "What's the current market price trend for rice in nearby mandis?",
    "How do I compute NDVI from drone imagery and what thresholds indicate stress?",
    "How many hours of light do tomato seedlings need in a greenhouse?",
]

headers = {"Content-Type": "application/json"}

def post_json(url, payload):
    data = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(url, data=data, headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode('utf-8'))


def get_json(url):
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.loads(resp.read().decode('utf-8'))


def synthesize_response(query, chunks):
    # Very small synthesis: join first 2 retrieved texts and prepend guidance
    texts = [c.get('text','') for c in chunks[:2]]
    joined = "\n\n".join(texts).strip()
    if not joined:
        joined = "No context found. Provide general advice: consult local extension office."
    resp = f"Advice for query: '{query}'\n\n{joined}\n\n(Disclaimer: simulated response for testing)"
    return resp


if __name__ == '__main__':
    recorded = []
    for q in queries:
        payload = {'query': q}
        try:
            start = time.time()
            with urllib.request.urlopen(urllib.request.Request(VECTOR_SERVER, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST'), timeout=10) as r:
                vec = json.loads(r.read().decode('utf-8'))
            retrieved = vec.get('retrieved_chunks', [])
            # simulate model time
            model_start = time.time()
            response_text = synthesize_response(q, retrieved)
            model_latency = (time.time() - model_start) * 1000.0
            total_latency = (time.time() - start) * 1000.0

            trace = {
                'action': 'chat',
                'query': q,
                'model': 'simulated-local-1',
                'response': response_text,
                'latency_ms': round(total_latency, 2),
                'retrieved_json': json.dumps(retrieved, ensure_ascii=False),
                'system_prompt': 'system: Provide concise agronomy advice using retrieved context',
                'status': 'ok',
            }

            resp = post_json(TRACE_SERVICE, trace)
            recorded.append(resp)
            print(f"Posted trace for query '{q}' -> {resp}")
        except Exception as e:
            print(f"Error for query '{q}': {e}")

    # Fetch exported scrubbed traces
    try:
        exported = get_json(EXPORT_ENDPOINT)
        open('export_traces_redact.json', 'w', encoding='utf-8').write(json.dumps(exported, indent=2, ensure_ascii=False))
        print('\nExported scrubbed traces saved to export_traces_redact.json')
        print('Export summary:', exported.get('count'))
    except Exception as e:
        print('Failed to fetch export-traces:', e)
