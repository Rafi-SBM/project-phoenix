"""
Main entry point for the autonomous self-healing system
FastAPI application with integrated orchestrator
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import List, Dict, Optional
from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel
import uvicorn

from autonomous_system.core import (
    CoreOrchestrator, get_orchestrator,
    AuthenticationManager, PermissionLevel,
    EventType, MetricType, MemoryType, MemoryPriority,
    MessageType
)
from autonomous_system.core.auth import UserRole
from autonomous_system.core.healing import SelfHealingEngine, Target
from autonomous_system.core.alerting import AlertManager
from autonomous_system.core.observability import render_prometheus
from autonomous_system.core.llm_system_integration import (
    initialize_llm_integration, get_llm_integrator,
    initialize_all_llm, shutdown_all_llm
)


# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


# Lifespan context for FastAPI
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifecycle"""
    # Startup
    logger.info("Starting Autonomous Self-Healing System...")
    orchestrator = get_orchestrator()
    initialized = await orchestrator.initialize()
    
    if not initialized:
        logger.error("Failed to initialize system")
        raise RuntimeError("System initialization failed")
    
    # Initialize LLM integration (graceful degradation if unavailable)
    logger.info("Initializing LLM integration layer...")
    initialize_llm_integration(orchestrator)
    await initialize_all_llm()

    # start the self-healing loop against real targets
    interval = int(os.getenv("HEALING_INTERVAL_SECONDS", "15"))
    engine = SelfHealingEngine(db_manager=orchestrator.db_manager, interval_seconds=interval)
    alerts = AlertManager(db_manager=orchestrator.db_manager)
    alerts.load()
    engine.set_alert_hook(alerts.dispatch)
    app.state.healing = engine
    app.state.alerts = alerts
    if os.getenv("HEALING_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off"):
        await engine.start()

    yield

    # Shutdown
    logger.info("Shutting down system...")
    await engine.stop()
    await shutdown_all_llm()
    await orchestrator.shutdown()


# Create FastAPI app with lifecycle
app = FastAPI(
    title="Autonomous Self-Healing System",
    description="Distributed system with self-correction, learning, and adaptation",
    version="0.1.0",
    lifespan=lifespan
)

# CORS origins from env (comma separated), default to the vite dev server.
# don't use "*" with credentials, browsers reject it anyway.
_cors_origins = [
    o.strip()
    for o in os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",")
    if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Rate limiting ---
# per-IP, RATE_LIMIT_PER_MINUTE requests a minute (0 turns it off). with
# REDIS_URL set the counter lives in Redis so the limit holds across replicas;
# without it, an in-process window is used (fine for a single process).
import time
from collections import deque, defaultdict

_RATE_LIMIT = int(os.getenv("RATE_LIMIT_PER_MINUTE", "300"))
_RATE_EXEMPT = {"/health", "/status", "/docs", "/openapi.json", "/redoc",
                "/metrics/prometheus"}
_REDIS_URL = os.getenv("REDIS_URL", "").strip()
_hits = defaultdict(deque)
_redis = None
_redis_down = False


def _get_redis():
    global _redis, _redis_down
    if _redis is None and not _redis_down:
        try:
            import redis.asyncio as redis_asyncio
            _redis = redis_asyncio.from_url(_REDIS_URL, decode_responses=True)
        except Exception as e:
            _redis_down = True
            logger.warning(f"redis rate-limit unavailable, using in-process: {e}")
    return _redis


async def _over_limit_redis(client_ip: str) -> bool:
    r = _get_redis()
    if r is None:
        return _over_limit_local(client_ip)
    try:
        bucket = int(time.time() // 60)
        key = f"ratelimit:{client_ip}:{bucket}"
        count = await r.incr(key)
        if count == 1:
            await r.expire(key, 60)
        return count > _RATE_LIMIT
    except Exception as e:
        # redis blipped; don't lock everyone out, fall back
        logger.warning(f"redis rate-limit error, falling back: {e}")
        return _over_limit_local(client_ip)


def _over_limit_local(client_ip: str) -> bool:
    now = time.time()
    hits = _hits[client_ip]
    while hits and hits[0] < now - 60:
        hits.popleft()
    if len(hits) >= _RATE_LIMIT:
        return True
    hits.append(now)
    return False


@app.middleware("http")
async def rate_limit(request, call_next):
    if _RATE_LIMIT <= 0 or request.url.path in _RATE_EXEMPT:
        return await call_next(request)
    client_ip = request.client.host if request.client else "unknown"
    over = await _over_limit_redis(client_ip) if _REDIS_URL else _over_limit_local(client_ip)
    if over:
        return JSONResponse(status_code=429, content={"error": "Rate limit exceeded"})
    return await call_next(request)


# --- Dependency Injection ---

# on by default. set REQUIRE_AUTH=false for local dev only.
AUTH_ENABLED = os.getenv("REQUIRE_AUTH", "true").strip().lower() not in (
    "0", "false", "no", "off",
)


async def get_token(authorization: str = Header(None)) -> str:
    """Pull the bearer token off the header and check it. 401 if it's bad."""
    if not AUTH_ENABLED:
        if authorization:
            parts = authorization.split()
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1]
        return "dev"

    if not authorization:
        raise HTTPException(
            status_code=401,
            detail="Missing authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail="Invalid Authorization header; expected 'Bearer <token>'",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = parts[1]
    if not get_orchestrator().auth_manager.verify_token(token):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token


def _authz(token: str, permission: PermissionLevel) -> bool:
    """Permission check that respects REQUIRE_AUTH (open when auth is off)."""
    if not AUTH_ENABLED:
        return True
    return get_orchestrator().verify_user_permission(token, permission)


def require(permission: PermissionLevel):
    """Dependency: valid token that also has the given permission."""
    async def _dependency(token: str = Depends(get_token)) -> str:
        if AUTH_ENABLED and not get_orchestrator().verify_user_permission(token, permission):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return token

    return _dependency


async def require_admin(token: str = Depends(get_token)) -> str:
    """Only let admins through. Used for user management."""
    if not AUTH_ENABLED:
        return token
    token_data = get_orchestrator().auth_manager.verify_token(token)
    if not token_data or token_data.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Admin only")
    return token


# --- Health & Status Endpoints ---

@app.get("/health")
async def health_check():
    """System health check including LLM status"""
    orchestrator = get_orchestrator()
    health = await orchestrator.health_check()
    
    # Add LLM integration health
    llm_integrator = get_llm_integrator()
    if llm_integrator:
        llm_health = await llm_integrator.get_health_status()
        health["llm"] = llm_health
    
    return health


@app.get("/status")
async def system_status():
    """Get system status"""
    orchestrator = get_orchestrator()
    return orchestrator.get_system_status()


# --- Authentication Endpoints ---

@app.post("/auth/login")
async def login(username: str, password: str):
    """User login"""
    orchestrator = get_orchestrator()
    token = orchestrator.authenticate_user(username, password)
    
    if not token:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    return {"token": token, "type": "bearer"}


class UserCreate(BaseModel):
    username: str
    email: str
    password: str
    role: str = "viewer"


@app.post("/auth/users")
async def create_user(payload: UserCreate, token: str = Depends(require_admin)):
    """Create a user. Admin only."""
    try:
        role = UserRole(payload.role)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid role")

    user_id = get_orchestrator().auth_manager.register_user(
        payload.username, payload.email, payload.password, role
    )
    if not user_id:
        raise HTTPException(status_code=409, detail="Username already exists")
    return {"user_id": user_id, "username": payload.username, "role": role.value}


@app.get("/auth/users")
async def list_users(token: str = Depends(require_admin)):
    """List users. Admin only."""
    users = [
        {
            "user_id": u.user_id,
            "username": u.username,
            "email": u.email,
            "role": u.role.value,
            "is_active": u.is_active,
        }
        for u in get_orchestrator().auth_manager.users.values()
    ]
    return {"users": users, "count": len(users)}


# --- Agent Management Endpoints ---

@app.post("/agents")
async def create_agent(
    agent_type: str,
    name: str,
    description: str = "",
    token: str = Depends(get_token)
):
    """Create a new agent"""
    orchestrator = get_orchestrator()
    
    # Verify permission
    if not _authz(token, PermissionLevel.CREATE):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    
    agent_id = orchestrator.create_agent(agent_type, name, description)
    
    if not agent_id:
        raise HTTPException(status_code=500, detail="Failed to create agent")
    
    return {
        "agent_id": agent_id,
        "agent_type": agent_type,
        "name": name,
        "status": "created"
    }


@app.get("/agents")
async def list_agents(token: str = Depends(get_token)):
    """List all agents"""
    orchestrator = get_orchestrator()
    
    if not _authz(token, PermissionLevel.READ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    
    agents = orchestrator.get_all_agents_status()
    return {"agents": agents, "count": len(agents)}


@app.get("/agents/{agent_id}")
async def get_agent(agent_id: str, token: str = Depends(get_token)):
    """Get agent details"""
    orchestrator = get_orchestrator()
    
    if not _authz(token, PermissionLevel.READ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    
    status = orchestrator.get_agent_status(agent_id)
    
    if not status:
        raise HTTPException(status_code=404, detail="Agent not found")
    
    return status


# --- Task Execution Endpoints ---

@app.post("/agents/{agent_id}/tasks")
async def execute_task(
    agent_id: str,
    task_data: dict,
    token: str = Depends(get_token)
):
    """Execute task on agent"""
    orchestrator = get_orchestrator()
    
    if not _authz(token, PermissionLevel.EXECUTE):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    
    result = await orchestrator.execute_task(agent_id, task_data)
    return result


# --- Memory Management Endpoints ---

class MemoryCreate(BaseModel):
    content: Dict
    memory_type: str
    agent_id: Optional[str] = None
    tags: Optional[List[str]] = None


@app.post("/memory")
async def store_memory(
    payload: MemoryCreate,
    token: str = Depends(require(PermissionLevel.CREATE)),
):
    """Store a memory item (JSON body)."""
    orchestrator = get_orchestrator()

    try:
        mt = MemoryType[payload.memory_type.upper()]
    except KeyError:
        raise HTTPException(status_code=400, detail="Invalid memory type")

    memory_id = orchestrator.store_memory(
        content=payload.content,
        memory_type=mt,
        agent_id=payload.agent_id,
        tags=payload.tags or [],
    )
    return {"memory_id": memory_id, "status": "stored"}


# keep /memory/search above /memory/{memory_id} or "search" gets read as an id
@app.get("/memory/search")
async def search_memories(
    query: str = None,
    agent_id: str = None,
    memory_type: str = None,
    token: str = Depends(get_token)
):
    """Search memories"""
    orchestrator = get_orchestrator()

    if not _authz(token, PermissionLevel.READ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    try:
        mt = MemoryType[memory_type.upper()] if memory_type else None
    except KeyError:
        raise HTTPException(status_code=400, detail="Invalid memory type")

    memories = orchestrator.search_memories(
        query=query,
        agent_id=agent_id,
        memory_type=mt
    )

    return {"memories": memories, "count": len(memories)}


@app.get("/memory/{memory_id}")
async def retrieve_memory(
    memory_id: str,
    token: str = Depends(get_token)
):
    """Retrieve memory"""
    orchestrator = get_orchestrator()

    if not _authz(token, PermissionLevel.READ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    memory = orchestrator.retrieve_memory(memory_id)

    if not memory:
        raise HTTPException(status_code=404, detail="Memory not found")

    return memory


# --- Monitoring & Logging Endpoints ---

@app.get("/metrics")
async def get_metrics(
    metric_type: str = None,
    token: str = Depends(get_token)
):
    """Get system metrics"""
    orchestrator = get_orchestrator()
    
    if not _authz(token, PermissionLevel.READ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    
    try:
        mt = MetricType[metric_type.upper()] if metric_type else None
    except KeyError:
        raise HTTPException(status_code=400, detail="Invalid metric type")
    
    metrics = orchestrator.get_system_metrics(mt)
    return {"metrics": metrics, "count": len(metrics)}


@app.get("/alerts")
async def get_alerts(token: str = Depends(get_token)):
    """Get active alerts"""
    orchestrator = get_orchestrator()
    
    if not _authz(token, PermissionLevel.READ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    
    alerts = orchestrator.get_active_alerts()
    return {"alerts": alerts, "count": len(alerts)}


@app.get("/logs")
async def get_logs(
    limit: int = 100,
    token: str = Depends(get_token)
):
    """Get system logs"""
    orchestrator = get_orchestrator()
    
    if not _authz(token, PermissionLevel.READ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    
    logs = orchestrator.get_system_logs(limit)
    return {"logs": logs, "count": len(logs)}


@app.get("/events")
async def get_events(
    event_type: str = None,
    limit: int = 100,
    token: str = Depends(get_token)
):
    """Get event history"""
    orchestrator = get_orchestrator()
    
    if not _authz(token, PermissionLevel.READ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    
    try:
        et = EventType[event_type.upper()] if event_type else None
    except KeyError:
        raise HTTPException(status_code=400, detail="Invalid event type")
    
    events = orchestrator.get_event_history(et, limit)
    return {"events": events, "count": len(events)}


# --- Message Passing Endpoints ---

class MessageCreate(BaseModel):
    sender_id: str
    receiver_id: str
    message_type: str
    content: Dict


@app.post("/messages")
async def send_message(
    payload: MessageCreate,
    token: str = Depends(require(PermissionLevel.EXECUTE)),
):
    """Send a message between agents (JSON body)."""
    orchestrator = get_orchestrator()

    try:
        mt = MessageType[payload.message_type.upper()]
    except KeyError:
        raise HTTPException(status_code=400, detail="Invalid message type")

    message_id = orchestrator.send_message(
        sender_id=payload.sender_id,
        receiver_id=payload.receiver_id,
        message_type=mt,
        content=payload.content,
    )

    return {"message_id": message_id, "status": "sent"}


@app.get("/messages/{agent_id}")
async def get_messages(
    agent_id: str,
    token: str = Depends(get_token)
):
    """Get pending messages for agent"""
    orchestrator = get_orchestrator()
    
    if not _authz(token, PermissionLevel.READ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    
    messages = orchestrator.get_pending_messages(agent_id)
    return {"messages": messages, "count": len(messages)}


# --- LLM Integration Endpoints ---

@app.get("/llm/health")
async def llm_health_check(token: str = Depends(require(PermissionLevel.READ))):
    """Get LLM integration health status"""
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    
    llm_integrator = get_llm_integrator()
    if not llm_integrator:
        return {"status": "not_initialized", "llm_available": False}
    
    health = await llm_integrator.get_health_status()
    return health


@app.post("/llm/analyze_error")
async def llm_analyze_error(
    payload: dict,
    token: str = Depends(require(PermissionLevel.EXECUTE))
):
    """
    Analyze error with LLM reasoning
    Provides root cause analysis and recommendations
    """
    llm_integrator = get_llm_integrator()
    if not llm_integrator:
        return {"error": "LLM not initialized"}
    
    try:
        # Create error context for LLM analysis
        from autonomous_system.core.error_detection import ErrorContext, ErrorSeverity, ErrorType
        from datetime import datetime
        
        error_type_str = payload.get("error_type", "UNKNOWN_ERROR")
        error_message = payload.get("error_message", "Unknown error")
        context = payload.get("context", {})
        
        # Map string to ErrorType enum
        try:
            error_type = ErrorType[error_type_str]
        except KeyError:
            error_type = ErrorType.UNKNOWN_ERROR
        
        error_ctx = ErrorContext(
            agent_id="api-request",
            operation="error_analysis",
            timestamp=datetime.now(),
            error_type=error_type,
            severity=ErrorSeverity.MODERATE,
            message=error_message,
            stack_trace="",
            metadata=context
        )
        
        result = await llm_integrator.analyze_error_with_reasoning(error_ctx)
        return result
    except Exception as e:
        logger.error(f"Error in LLM analysis endpoint: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"LLM analysis failed: {str(e)}")


@app.post("/llm/explain_correction")
async def llm_explain_correction(
    error_message: str,
    strategy: str,
    result: str = None,
    token: str = Depends(require(PermissionLevel.EXECUTE))
):
    """
    Generate natural language explanation for correction decision
    """
    llm_integrator = get_llm_integrator()
    if not llm_integrator or not llm_integrator.llm_enabled:
        return {"explanation": f"Applied strategy: {strategy}"}
    
    try:
        explanation = await llm_integrator.explain_correction_decision(
            error_message,
            strategy,
            result
        )
        return {"explanation": explanation, "strategy": strategy}
    except Exception as e:
        logger.error(f"Error in LLM explanation endpoint: {e}")
        raise HTTPException(status_code=500, detail=f"Explanation generation failed: {str(e)}")


@app.post("/llm/detect_patterns")
async def llm_detect_patterns(
    errors: List[Dict] = None,
    token: str = Depends(require(PermissionLevel.EXECUTE))
):
    """
    Use LLM to detect patterns across multiple errors
    """
    llm_integrator = get_llm_integrator()
    if not llm_integrator or not llm_integrator.llm_enabled:
        return {"patterns_found": 0, "patterns": []}
    
    if not errors:
        return {"error": "No errors provided"}
    
    try:
        patterns = await llm_integrator.detect_error_patterns(errors)
        return patterns
    except Exception as e:
        logger.error(f"Error in pattern detection endpoint: {e}")
        raise HTTPException(status_code=500, detail=f"Pattern detection failed: {str(e)}")


@app.post("/llm/optimize")
async def llm_optimize_system(
    system_state: Dict = None,
    metrics: Dict = None,
    token: str = Depends(require(PermissionLevel.EXECUTE))
):
    """
    Get LLM recommendations for system optimization
    """
    llm_integrator = get_llm_integrator()
    if not llm_integrator or not llm_integrator.llm_enabled:
        return {"recommendations": []}
    
    if not system_state or not metrics:
        return {"error": "system_state and metrics required"}
    
    try:
        recommendations = await llm_integrator.recommend_optimizations(
            system_state,
            metrics
        )
        return {"recommendations": recommendations, "count": len(recommendations)}
    except Exception as e:
        logger.error(f"Error in optimization endpoint: {e}")
        raise HTTPException(status_code=500, detail=f"Optimization failed: {str(e)}")


# --- Agent Management Endpoints ---

@app.patch("/agents/{agent_id}")
async def update_agent(
    agent_id: str,
    updates: Dict = None,
    token: str = Depends(require(PermissionLevel.UPDATE))
):
    """
    Update an agent with new configuration or parameters
    """
    orchestrator = get_orchestrator()
    if not updates:
        raise HTTPException(status_code=400, detail="Updates required")
    
    try:
        agent = orchestrator.get_agent(agent_id)
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
        
        # Update agent properties
        for key, value in updates.items():
            if hasattr(agent, key):
                setattr(agent, key, value)
        
        return {"status": "updated", "agent_id": agent_id, "updates": updates}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating agent: {e}")
        raise HTTPException(status_code=500, detail=f"Update failed: {str(e)}")


@app.delete("/agents/{agent_id}")
async def delete_agent(
    agent_id: str,
    token: str = Depends(require(PermissionLevel.DELETE))
):
    """
    Delete an agent and clean up its resources
    """
    orchestrator = get_orchestrator()
    
    try:
        agent = orchestrator.get_agent(agent_id)
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
        
        # Remove agent from orchestrator
        orchestrator.remove_agent(agent_id)
        
        return {"status": "deleted", "agent_id": agent_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting agent: {e}")
        raise HTTPException(status_code=500, detail=f"Deletion failed: {str(e)}")


@app.post("/agents/{agent_id}/start")
async def start_agent(
    agent_id: str,
    token: str = Depends(require(PermissionLevel.EXECUTE))
):
    """
    Start an agent and begin its execution
    """
    orchestrator = get_orchestrator()
    
    try:
        agent = orchestrator.get_agent(agent_id)
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
        
        await agent.start()
        
        return {"status": "started", "agent_id": agent_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error starting agent: {e}")
        raise HTTPException(status_code=500, detail=f"Start failed: {str(e)}")


@app.post("/agents/{agent_id}/stop")
async def stop_agent(
    agent_id: str,
    token: str = Depends(require(PermissionLevel.EXECUTE))
):
    """
    Stop an agent and halt its execution
    """
    orchestrator = get_orchestrator()
    
    try:
        agent = orchestrator.get_agent(agent_id)
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
        
        await agent.stop()
        
        return {"status": "stopped", "agent_id": agent_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error stopping agent: {e}")
        raise HTTPException(status_code=500, detail=f"Stop failed: {str(e)}")


# --- Memory Management Endpoints ---

@app.delete("/memory/{memory_id}")
async def delete_memory(
    memory_id: str,
    token: str = Depends(require(PermissionLevel.DELETE))
):
    """
    Delete a memory entry and clear associated data
    """
    orchestrator = get_orchestrator()
    
    try:
        # Delete from memory system
        success = await orchestrator.delete_memory(memory_id)
        
        if not success:
            raise HTTPException(status_code=404, detail=f"Memory {memory_id} not found")
        
        return {"status": "deleted", "memory_id": memory_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting memory: {e}")
        raise HTTPException(status_code=500, detail=f"Deletion failed: {str(e)}")


# --- Corrections Management Endpoints ---

@app.get("/corrections")
async def list_corrections(
    agent_id: str = None,
    limit: int = 50,
    token: str = Depends(require(PermissionLevel.READ))
):
    """
    List all corrections or corrections for a specific agent
    """
    orchestrator = get_orchestrator()
    
    try:
        corrections = await orchestrator.get_corrections(agent_id, limit)
        return {
            "corrections": corrections,
            "count": len(corrections),
            "agent_id": agent_id
        }
    except Exception as e:
        logger.error(f"Error listing corrections: {e}")
        raise HTTPException(status_code=500, detail=f"Listing failed: {str(e)}")


@app.get("/corrections/{correction_id}")
async def get_correction(
    correction_id: str,
    token: str = Depends(require(PermissionLevel.READ))
):
    """
    Get detailed information about a specific correction
    """
    orchestrator = get_orchestrator()
    
    try:
        correction = await orchestrator.get_correction(correction_id)
        
        if not correction:
            raise HTTPException(status_code=404, detail=f"Correction {correction_id} not found")
        
        return correction
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting correction: {e}")
        raise HTTPException(status_code=500, detail=f"Retrieval failed: {str(e)}")


@app.post("/corrections/{correction_id}/replay")
async def replay_correction(
    correction_id: str,
    token: str = Depends(require(PermissionLevel.EXECUTE))
):
    """
    Replay a correction to reapply its changes
    """
    orchestrator = get_orchestrator()
    
    try:
        correction = await orchestrator.get_correction(correction_id)
        
        if not correction:
            raise HTTPException(status_code=404, detail=f"Correction {correction_id} not found")
        
        # Replay the correction
        result = await orchestrator.replay_correction(correction_id)
        
        return {
            "status": "replayed",
            "correction_id": correction_id,
            "result": result
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error replaying correction: {e}")
        raise HTTPException(status_code=500, detail=f"Replay failed: {str(e)}")


# --- Authentication Token Endpoints ---

@app.post("/auth/token")
async def generate_token(
    username: str = None,
    password: str = None
):
    """
    Generate a new API token for authentication
    """
    if not username or not password:
        raise HTTPException(status_code=400, detail="Username and password required")

    token_data = get_orchestrator().auth_manager.authenticate(username, password)
    if not token_data:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    return {
        "access_token": token_data.token,
        "token_type": "bearer",
        "expires_in": 3600,
    }


@app.post("/auth/refresh")
async def refresh_token(
    token: str = Depends(get_token)
):
    """
    Refresh an existing API token
    """
    new_token_data = get_orchestrator().auth_manager.refresh_token(token)
    if not new_token_data:
        raise HTTPException(status_code=401, detail="Token refresh failed")

    return {
        "access_token": new_token_data.token,
        "token_type": "bearer",
        "expires_in": 3600,
    }


@app.delete("/auth/revoke")
async def revoke_token(
    token: str = Depends(get_token)
):
    """
    Revoke an API token and invalidate it
    """
    success = get_orchestrator().auth_manager.revoke_token(token)
    return {
        "status": "revoked" if success else "revocation failed",
        "token_revoked": success,
    }


# --- Self-healing Endpoints ---

class TargetCreate(BaseModel):
    name: str
    kind: str = "http"                 # "http" or "container"
    url: Optional[str] = None
    container: Optional[str] = None
    timeout_seconds: float = 5.0
    unhealthy_after: int = 1
    max_restarts: int = 3
    cpu_threshold: Optional[float] = None
    mem_threshold: Optional[float] = None
    driver: str = "docker"
    max_replicas: int = 3
    latency_sigma: Optional[float] = None
    muted: bool = False
    depends_on: Optional[List[str]] = None
    metric_query: Optional[str] = None
    metric_threshold: Optional[float] = None
    prometheus_url: Optional[str] = None


@app.post("/healing/targets")
async def add_healing_target(payload: TargetCreate, token: str = Depends(require(PermissionLevel.CREATE))):
    """Register a real target to monitor and heal."""
    if not payload.url and not payload.container and not payload.metric_query:
        raise HTTPException(status_code=400, detail="Provide a url, container and/or metric_query")
    target = Target(
        name=payload.name, kind=payload.kind, url=payload.url, container=payload.container,
        timeout_seconds=payload.timeout_seconds, unhealthy_after=payload.unhealthy_after,
        max_restarts=payload.max_restarts, cpu_threshold=payload.cpu_threshold,
        mem_threshold=payload.mem_threshold, driver=payload.driver,
        max_replicas=payload.max_replicas, latency_sigma=payload.latency_sigma,
        muted=payload.muted, depends_on=payload.depends_on,
        metric_query=payload.metric_query, metric_threshold=payload.metric_threshold,
        prometheus_url=payload.prometheus_url,
    )
    app.state.healing.add_target(target)
    return {"status": "registered", "target": target.to_dict()}


@app.get("/healing/targets")
async def list_healing_targets(token: str = Depends(require(PermissionLevel.READ))):
    targets = [t.to_dict() for t in app.state.healing.targets.values()]
    return {"targets": targets, "count": len(targets)}


@app.delete("/healing/targets/{name}")
async def delete_healing_target(name: str, token: str = Depends(require(PermissionLevel.DELETE))):
    if not app.state.healing.remove_target(name):
        raise HTTPException(status_code=404, detail=f"Target {name} not found")
    return {"status": "removed", "name": name}


@app.post("/healing/targets/{name}/mute")
async def mute_target(name: str, token: str = Depends(require(PermissionLevel.UPDATE))):
    """Keep watching the target but stop acting on it (maintenance window)."""
    t = app.state.healing.targets.get(name)
    if not t:
        raise HTTPException(status_code=404, detail=f"Target {name} not found")
    t.muted = True
    app.state.healing.add_target(t)
    return {"status": "muted", "name": name}


@app.post("/healing/targets/{name}/unmute")
async def unmute_target(name: str, token: str = Depends(require(PermissionLevel.UPDATE))):
    t = app.state.healing.targets.get(name)
    if not t:
        raise HTTPException(status_code=404, detail=f"Target {name} not found")
    t.muted = False
    app.state.healing.add_target(t)
    return {"status": "unmuted", "name": name}


@app.get("/healing/targets/{name}/images")
async def list_target_images(name: str, token: str = Depends(require(PermissionLevel.READ))):
    """Image history seen for a target, oldest first."""
    t = app.state.healing.targets.get(name)
    if not t:
        raise HTTPException(status_code=404, detail=f"Target {name} not found")
    return {"name": name, "images": t.image_history, "current": t.last_good_image}


class RollbackRequest(BaseModel):
    image: Optional[str] = None


@app.post("/healing/targets/{name}/rollback")
async def rollback_target(name: str, payload: RollbackRequest = None,
                          token: str = Depends(require(PermissionLevel.EXECUTE))):
    """Redeploy a target from a chosen image (default: one version back)."""
    image = payload.image if payload else None
    result = await app.state.healing.rollback_to(name, image)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/healing/run")
async def run_healing_cycle(token: str = Depends(require(PermissionLevel.EXECUTE))):
    """Run one monitor/detect/recover cycle now and return any incidents."""
    incidents = await app.state.healing.run_cycle()
    return {"incidents": incidents, "count": len(incidents)}


@app.get("/healing/incidents")
async def list_healing_incidents(limit: int = 100, token: str = Depends(require(PermissionLevel.READ))):
    incidents = app.state.healing.get_incidents(limit)
    return {"incidents": incidents, "count": len(incidents)}


@app.get("/healing/stats")
async def healing_stats(token: str = Depends(require(PermissionLevel.READ))):
    """Recovery success rates and mean-time-to-recovery from real outcomes."""
    engine = app.state.healing
    return {"stats": engine.stats, "mttr_ms": engine.mttr_avg()}


class WebhookCreate(BaseModel):
    name: str
    url: str
    min_severity: str = "info"            # low | info | warning | critical
    failures: Optional[List[str]] = None  # only these failure kinds, empty = all


@app.post("/healing/webhooks")
async def add_webhook(payload: WebhookCreate, token: str = Depends(require(PermissionLevel.CREATE))):
    """Register a webhook that gets POSTed matching incidents."""
    if not payload.url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="url must be http(s)")
    if payload.min_severity not in ("low", "info", "warning", "critical"):
        raise HTTPException(status_code=400, detail="invalid min_severity")
    app.state.alerts.add(payload.name, payload.url, payload.min_severity, payload.failures)
    return {"status": "registered", "name": payload.name}


@app.get("/healing/webhooks")
async def list_webhooks(token: str = Depends(require(PermissionLevel.READ))):
    hooks = app.state.alerts.list()
    return {"webhooks": hooks, "count": len(hooks)}


@app.delete("/healing/webhooks/{name}")
async def delete_webhook(name: str, token: str = Depends(require(PermissionLevel.DELETE))):
    if not app.state.alerts.remove(name):
        raise HTTPException(status_code=404, detail=f"Webhook {name} not found")
    return {"status": "removed", "name": name}


# set METRICS_PUBLIC=true to let a scraper read /metrics/prometheus without a token
_METRICS_PUBLIC = os.getenv("METRICS_PUBLIC", "false").strip().lower() not in (
    "0", "false", "no", "off", "",
)


async def _metrics_guard(authorization: str = Header(None)) -> str:
    if _METRICS_PUBLIC or not AUTH_ENABLED:
        return "scrape"
    token = await get_token(authorization)
    if not get_orchestrator().verify_user_permission(token, PermissionLevel.READ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    return token


@app.get("/metrics/prometheus")
async def prometheus_metrics(token: str = Depends(_metrics_guard)):
    """Healing loop state and policy in Prometheus text format."""
    return PlainTextResponse(render_prometheus(app.state.healing))


# --- Error Handlers ---

@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc):
    """Handle HTTP exceptions"""
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.detail}
    )


@app.exception_handler(Exception)
async def general_exception_handler(request, exc):
    """Handle general exceptions"""
    logger.error(f"Unhandled exception: {exc}")
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error"}
    )


if __name__ == "__main__":
    # Run the server
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
        log_level="info"
    )
