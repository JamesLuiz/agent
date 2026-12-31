# Brewkeg-free serverless entry: wraps the FastAPI token endpoint app with Mangum.
from token_endpoint import app
from mangum import Mangum

handler = Mangum(app)
