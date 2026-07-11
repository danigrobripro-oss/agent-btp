from flask import Flask, request, jsonify
from flask_cors import CORS
from config import Config
from database import init_db
from ai_service import get_ai_response

app = Flask(__name__)
CORS(app)
init_db()

@app.route('/api/chat', methods=['POST'])
def chat():
    data = request.json
    response = get_ai_response(data.get('message'))
    return jsonify({"response": response})

if __name__ == "__main__":
    app.run(host='0.0.0.0', port=Config.PORT)
