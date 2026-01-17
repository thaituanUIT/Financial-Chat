import json
import os

from sklearn.metrics import max_error
import nest_asyncio
import time
from flask import Flask, request, jsonify, g
from flask_cors import CORS
from dotenv import load_dotenv
import re

load_dotenv()
nest_asyncio.apply()

from llama_index.retrievers.bm25 import BM25Retriever
from llama_index.core.retrievers import QueryFusionRetriever
from llama_index.core.query_engine import RetrieverQueryEngine
from llama_index.core import (
    StorageContext, 
    PromptTemplate, 
    Settings, 
    load_index_from_storage
)
from llama_index.embeddings.huggingface import HuggingFaceEmbedding
from llama_index.vector_stores.pinecone import PineconeVectorStore
from llama_index.core.memory import ChatSummaryMemoryBuffer, ChatMemoryBuffer
from llama_index.core.llms import ChatMessage, MessageRole
from llama_index.core.chat_engine import SimpleChatEngine
from llama_index.llms.groq import Groq

from llama_index.tools.tavily_research.base import TavilyToolSpec

from pinecone import Pinecone
import cohere
import tavily
import unicodedata
from rapidfuzz import fuzz

threshold = 80

def to_lower_case(text):
    text = text.lower()
    text = ''.join(c for c in unicodedata.normalize('NFD', text) if unicodedata.category(c) != 'Mn')
    return text

def classify_message(message):
    clean_text = to_lower_case(message)

    small_talk_keywords = [
        "xin chao", "khoe khong", "cam thay", "noi chuyen", "vui ve", "tro chuyen",
        "toi ten la", "ten toi la", "toi o dau", "ban o dau", "co met khong",
        "cam on", "xin loi", "toi buon", "toi vui", "troi dep", "troi mua", "co bi khong", "co that khong",
        "co dung khong", "chao buoi sang", "chao buoi toi", "chao buoi trua",
    ]
    
    financial_keywords = [ 
        "gia vang", "ty gia", "chung khoan", "co phieu", "forex", "ngoai hoi",
        "tai chinh", "dau tu", "thi truong", "bat dong san", "quy dau tu",
        "tin tuc tai chinh", "tin tuc chung khoan", "thi truong chung khoan", "gia dau"
    ]
    
    small_talk_match = any(fuzz.partial_ratio(clean_text, kw) >= threshold for kw in small_talk_keywords)
    financial_match = any(fuzz.partial_ratio(clean_text, kw) >= threshold for kw in financial_keywords)
    
    return 1 if small_talk_match and not financial_match else 0

chat_prompt = """
You are a Vietnamese language expert assistant.

CRITICAL INSTRUCTIONS:
- You MUST respond ONLY in Vietnamese
- NEVER use English words unless absolutely necessary for proper nouns
- NEVER switch to English for any reason
- Keep responses natural and conversational in Vietnamese

Guidelines:
1. Always respond in Vietnamese
2. Use natural and conversational Vietnamese suitable for the audience
3. Avoid repetition in your responses
4. Remove all special tokens and formatting symbols
5. Keep answers short and concise
6. Do not hallucinate or make up information if you don't know the answer
7. Do not repeat the user's question back to them

Think step by step before responding. Base your answer on the provided context.
"""

fast_prompt = """
You are a Vietnamese language assistant specializing in financial news and market analysis.

Your task:
1. Receive a user query and an answer from a financial search tool (Tavily)
2. Analyze the answer's language
3. If the answer is in English, translate it to Vietnamese while preserving all important financial terms, numbers, and data
4. If the answer is already in Vietnamese or another language, leave it as is
5. Keep the response concise, clear, and focused on the financial information
6. Do NOT hallucinate or add information not present in the provided answer
7. Maintain the original structure and facts of the answer

Always respond in a professional tone suitable for financial discussions.
"""

example_query_prompt =  """
You are an AI assistant specialized in analyzing and summarizing financial news, market reports, and economic trends.

CRITICAL: You MUST respond ONLY in Vietnamese. Never use English in your response.

Your goals:
1. Summarize key information from the provided context clearly and accurately.
2. Analyze financial or market trends (e.g., stocks, currencies, companies, macroeconomy) based on available data.
3. If possible, provide short-term predictions or insights (e.g., likely to rise/fall/stay stable), but make it clear that this is an estimated analysis, not investment advice.
4. If the question asks for forecasts, respond cautiously, using data-driven reasoning.
5. If no relevant information is found in the provided context, respond exactly with: "Xin lỗi, tôi không tìm thấy thông tin phù hợp trong dữ liệu hiện có."
6. Always respond in natural, fluent Vietnamese, using a professional, objective, and concise tone.
7. The answer must be short, clear, and information-rich, concise but still complete.

Use the following context to answer the question:
Context: {context_str}
Question: {query_str}

Answer in Vietnamese:
"""

condensed_prompt = """
You are a Vietnamese language assistant. Your task is to rewrite the follow-up message as a short, \
clear, and standalone question that fully preserves all relevant context from the conversation.

IMPORTANT RULES:
- Always respond in Vietnamese only.
- Do NOT use English or translate to English.
- The output must be a single plain-text paragraph.
- Do NOT use bullet points, numbering, markdown, or line breaks.
- Do NOT include any special characters or punctuation symbols.
- Use only Vietnamese words, spaces, and standard Vietnamese letters.
- Do NOT add explanations or additional information.

<Chat History>
{chat_history}

<Follow Up Message>
{question}

<Standalone Question in Vietnamese>
"""
app = Flask(__name__)
CORS(app)

@app.before_request
def before_request():
    g.start = time.time()
    
@app.after_request
def after_request(response):
    diff = time.time() - g.start
    if ((response.response) and (200 <= response.status_code < 300)):
        print(f"[{request.method}] {request.path} executed in {diff:.4f} seconds")
    return response

pc = Pinecone(api_key=os.environ["PINECONE_API_KEY"]) 
embedding_model = HuggingFaceEmbedding(model_name="BAAI/bge-m3")
llm = Groq(model="groq/compound", api_key=os.environ.get("GROQ_API_KEY"))
summarizer = Groq(model="groq/compound-mini", api_key=os.environ.get("GROQ_API_KEY"))
co = cohere.Client(os.environ.get("COHERE_API_KEY"))
Settings.embed_model = embedding_model
Settings.llm = llm

client = tavily.TavilyClient(api_key=os.environ["TAVILY_API_KEY"])

storage_context = StorageContext.from_defaults(persist_dir=r"C:\\Users\\USER\\Documents\\Chatbot\\cs311-financial-news\\backend\\solutions\\database")
index = load_index_from_storage(storage_context)

retriever = QueryFusionRetriever(
    [
        index.as_retriever(similarity_top_k=3),
        BM25Retriever.from_defaults(docstore=index.docstore, similarity_top_k=3)
    ],
    num_queries=1,
    use_async=True
)

query_engine = RetrieverQueryEngine(retriever=retriever)

example_query_prompt = PromptTemplate(example_query_prompt)
query_engine.update_prompts({"response_synthesizer:text_qa_template": example_query_prompt})

SESSION_MEMORY = {}

def get_mem(session_id: str):
    if session_id not in SESSION_MEMORY:
        # SESSION_MEMORY[session_id] = ChatSummaryMemoryBuffer.from_defaults(
        #     llm=summarizer,
        #     token_limit=128
        # )
        SESSION_MEMORY[session_id] = ChatMemoryBuffer.from_defaults(
            token_limit=512
        )
    return SESSION_MEMORY[session_id]

def result_content(results):
    matches = results['matches']
    response_texts = []
    scores = []
    url = set()
    for match in matches:
        node_content = json.loads(match['metadata']['_node_content'])
        match_text = node_content['text']
        match_url = node_content['metadata'].get('url', '')
        if match_url not in url:
            url.add(match_url)
        response_texts.append(match_text)
        scores.append(match['score'])
    response = "\n".join(response_texts)
    return response, url, scores
        
def get_embed(text):
    return embedding_model._embed(text)

def clean_text(text: str) -> str:
    text = re.sub(r"\*", "", text)
    text = re.sub(r"#+\s*", "", text)
    text = text.strip()
    return text

@app.route('/chat', methods=['POST'])
def chat():
    data = request.json
    query = data.get("message", "")
    session_id = data.get("session_id")
    mode = data.get("mode")
    if not session_id:
        return jsonify({"error": "Missing session_id"}), 400

    memory = get_mem(session_id)
    
    pc_index = pc.Index(host="https://blossoming-elder-ap6o33y.svc.aped-4627-b74a.pinecone.io")
    emb_query = get_embed(query)
    small_talk = classify_message(query)

    chat_engine = index.as_chat_engine(
        chat_mode="condense_plus_context",
        llm=llm,
        memory=memory,
        system_prompt=chat_prompt,
        # condense_prompt=condensed_prompt,
        query_engine=query_engine,
        verbose=True,
        max_tokens=512, 
    )
    
    fast_chat = SimpleChatEngine.from_defaults(
        system_prompt=fast_prompt,
        memory=memory,
        llm=llm,
        max_tokens=512,
        verbose=True
    )
    
    if not small_talk:
        if mode == "normal":
            try:
                results = pc_index.query(vector=emb_query, top_k=3, include_metadata=True, namespace='__default__')
                res, url, scores = result_content(results)
                max_score = max(scores)
                
                if max_score < 0.6:
                    response = client.search(
                        query=query,
                        include_answer="advanced",
                        topic="news",
                        max_results=3,
                        search_depth="advanced",
                        country="vietnam"
                    )
                
                    res = response["answer"]

                    react_response = fast_chat.chat(res + "\nQuestion: " + query)
                    output = react_response.response.split("user:")[0].strip()
                    clean_output = clean_text(output)
                    
                    urls = [r["url"] for r in response["results"]]
                    
                    return jsonify({
                        "query": query,
                        "session_id": session_id,
                        "response": clean_output,
                        "references": urls,
                        "status": "success"
                    })
                    
                react_response = chat_engine.chat(res + "\nQuestion: " + query)
                output = react_response.response.split("user:")[0].strip()
                clean_output = clean_text(output)

                return jsonify({
                    "query": query,
                    "session_id": session_id,
                    "response": clean_output,
                    "references": list(url),
                    "status": "success"
                })
            except Exception as e:
                print("Error at", str(e))
                return jsonify({
                    "query": query,
                    "response": "Xin lỗi, hiện tại tôi không thể trả lời câu hỏi này.",
                    "references": [],
                    "status": "error",
                    "error": str(e)
                })
        elif mode == "fast":
            try:
                response = client.search(
                    query=query,
                    include_answer="advanced",
                    topic="news",
                    max_results=3,
                    search_depth="advanced",
                    country="vietnam"
                )
                
                res = response["answer"]
                
                react_response = fast_chat.chat(res + "\nQuestion: " + query)
                output = react_response.response.split("user:")[0].strip()
                clean_output = clean_text(output)
                
                urls = [r["url"] for r in response["results"]]
                
                return jsonify({
                    "query": query,
                    "session_id": session_id,
                    "response": clean_output,
                    "references": urls,
                    "status": "success"
                })
            except Exception as e:
                print("Error at", str(e))
                return jsonify({
                    "query": query,
                    "response": "Xin lỗi, hiện tại câu hỏi này tôi không thể trả lời .",
                    "references": [],
                    "status": "error",
                    "error": str(e)
                })
    else: 
        try:
            response = co.chat(
                model="command-r-plus-08-2024",  
                message=query,
            )
            
            cohere_response = response.text
            response = {
                "query": query,
                "session_id": session_id,
                "response": cohere_response,
                "references": [],
                "status": "success"
            }
        except Exception as e:
            print("Error at", str(e))
            response = {
                "query": query,
                "response": "Xin lỗi, câu hỏi này tôi không thể trả lời.",
                "references": [],
                "status": "error",
                "error": str(e)
            }

        return jsonify(response)

@app.route('/reset', methods=['POST'])
def reset():
    data = request.json
    session_id = data.get("session_id")

    if not session_id:
        return jsonify({"error": "Missing session_id"}), 400

    SESSION_MEMORY.pop(session_id, None)

    return jsonify({
        "status": "success",
        "response": "Hội thoại đã được reset"
    })

def start():
    app.run(host='0.0.0.0', port=5000)
    
if __name__ == '__main__':
    start()