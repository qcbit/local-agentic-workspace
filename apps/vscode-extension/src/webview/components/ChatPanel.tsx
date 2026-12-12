import React, { useState, useEffect, useRef } from 'react';

declare const acquireVsCodeApi: any;

const vscode = (window as any).vscodeApi || ((window as any).vscodeApi = acquireVsCodeApi());

type ChatSession = {
    id: string;
    title: string;
    timestamp: number;
};

const previousState = vscode.getState() || { 
    sessions: [],
    currentSessionId: Date.now().toString(),
    messages: [], 
    input: '', 
    isAutoApprove: false,
    isLoading: false
};

export const ChatPanel: React.FC = () => {
    const [messages, setMessages] = useState<{ role: string, content: string }[]>(previousState.messages);
    const [input, setInput] = useState<string>(previousState.input);
    const [isAutoApprove, setIsAutoApprove] = useState<boolean>(previousState.isAutoApprove);
    const [isLoading, setIsLoading] = useState<boolean>(false);
    const [isPaused, setIsPaused] = useState<boolean>(false);
    const [currentThought, setCurrentThought] = useState<string>("");
    const textareaRef = useRef<HTMLTextAreaElement>(null);
    const [sessions, setSessions] = useState<ChatSession[]>(previousState.sessions || []);
    const [currentSessionId, setCurrentSessionId] = useState<string>(previousState.currentSessionId || Date.now().toString());
    const [isHistoryOpen, setIsHistoryOpen] = useState(false);
    const [searchQuery, setSearchQuery] = useState("");
    const [isReflecting, setIsReflecting] = useState(false);
    const [reflectionText, setReflectionText] = useState("");
    const [isLoadingHistory, setIsLoadingHistory] = useState<boolean>(false);
    const scrollContainerRef = useRef<HTMLDivElement>(null);
    const [isAutoScrollEnabled, setIsAutoScrollEnabled] = useState(true);
    const [reasoningEffort, setReasoningEffort] = useState<string>('');

    useEffect(() => {
        vscode.setState({
            sessions,
            currentSessionId,
            messages,
            input,
            isAutoApprove,
            isLoading
        });
    }, [sessions, currentSessionId, messages, input, isAutoApprove, isLoading]);

    useEffect(() => {
        if (isHistoryOpen) {
            setIsLoadingHistory(true);
            // Debounce the SQLite search slightly
            const timeoutId = setTimeout(() => {
                vscode.postMessage({ command: 'loadHistoryList', query: searchQuery });
            }, 300);
            return () => clearTimeout(timeoutId);
        }
    }, [isHistoryOpen, searchQuery]);

    useEffect(() => {
        const handler = (event: MessageEvent) => {
            const message = event.data;
            if (message.command === 'agentThinking') {
                setMessages(prev => [...prev, { role: 'thought', content: message.text }]);
                setCurrentThought(message.text);
                setIsReflecting(false);
            } 
            else if (message.command === 'agentReflecting') {
                setIsReflecting(true);
                setReflectionText(message.text);
            }
            else if (message.command === 'sessionList') {
                setSessions(message.sessions);
                setIsLoadingHistory(false);
            }
            else if (message.command === 'agentPaused') {
                setIsPaused(true);
                setIsLoading(false);
                setCurrentThought("");
                setIsReflecting(false);
                setMessages(prev => [...prev, { role: 'error', content: '⚠️ Max iterations reached. The agent paused to prevent an infinite loop.' }]);
            }
            else if (message.command === 'injectMessage') {
                setMessages(prev => [...prev, { role: 'user', content: message.text }]);
                setIsLoading(true);
                setIsPaused(false);
                setCurrentThought("Initializing...");
                setIsReflecting(false);
                setIsAutoScrollEnabled(true);
            }
            else if (message.command === 'agentResponse') {
                setMessages(prev => [...prev, { role: 'agent', content: message.text }]);
                setIsLoading(false);
                setCurrentThought(""); 
                setIsReflecting(false);
            } 
            else if (message.command === 'agentError') {
                setMessages(prev => [...prev, { role: 'error', content: message.text }]);
                setIsLoading(false);
                setCurrentThought(""); 
                setIsReflecting(false);
            }
            else if (message.type === 'agent_stopped') {
                setMessages(prev => [...prev, { role: 'error', content: 'Agent task was manually canceled.' }]);
                setIsLoading(false);
                setIsPaused(false);
                setCurrentThought("");
                setIsReflecting(false);
            }
            else if (message.command === 'historyData') {
                if (message.error) {
                    console.error("Failed to load history:", message.error);
                    return;
                }
                // Update your React state with the untrimmed trajectory directly from SQLite
                setMessages(message.history);
            }
        };
        window.addEventListener('message', handler);
        return () => window.removeEventListener('message', handler);
    }, []);

    const handleScroll = () => {
        if (!scrollContainerRef.current) return;
        const { scrollTop, scrollHeight, clientHeight } = scrollContainerRef.current;
        const isAtBottom = Math.abs(scrollHeight - clientHeight - scrollTop) < 10;
        setIsAutoScrollEnabled(isAtBottom);
    };

    useEffect(() => {
        if (isAutoScrollEnabled && scrollContainerRef.current) {
            scrollContainerRef.current.scrollTop = scrollContainerRef.current.scrollHeight;
        }
    }, [messages, currentThought, reflectionText, isLoading, isAutoScrollEnabled]);

    const handleNewChat = () => {
        setMessages([]);
        setCurrentSessionId(Date.now().toString());
        setIsHistoryOpen(false);
        setIsPaused(false);
        vscode.postMessage({ type: 'reset_session' });
    };

    const loadSession = (session: ChatSession) => {
        setMessages([]); 
        setCurrentSessionId(session.id);
        setIsHistoryOpen(false);
        setIsPaused(false);
        setIsAutoScrollEnabled(true);
        
        vscode.postMessage({ command: 'fetchHistory', sessionId: session.id });
        vscode.postMessage({ type: 'restore_session', session_id: session.id });
    };

    const handleSend = () => {
        if (!input.trim() || isLoading) return;
        
        // 1. Capture the existing history before adding the new message
        const currentHistory = [...messages];
        
        setMessages(prev => [...prev, { role: 'user', content: input }]);
        setIsLoading(true);
        setIsPaused(false);
        setCurrentThought("Initializing..."); 
        setIsReflecting(false);
        setIsAutoScrollEnabled(true);
        
        vscode.postMessage({
            command: 'executeTask',
            sessionId: currentSessionId,
            goal: input,
            autoApprove: isAutoApprove,
            messages: currentHistory // 🎯 Forward the UI history to the extension host
        });
        
        setInput('');
        if (textareaRef.current) {
            textareaRef.current.style.height = 'auto';
        }
    };

    const handleInject = () => {
        if (!input.trim()) return;
        
        // Add the message to the UI instantly so the user sees it
        const injectedText = `⚠️ [User Input Interjected]: ${input}`;
        setMessages(prev => [...prev, { role: 'user', content: injectedText }]);
        setIsAutoScrollEnabled(true);
        
        vscode.postMessage({
            command: 'injectMessage',
            text: input
        });
        
        setInput('');
        if (textareaRef.current) {
            textareaRef.current.style.height = 'auto';
        }
    };

    const handleInputChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
        setInput(e.target.value);
        if (textareaRef.current) {
            textareaRef.current.style.height = 'auto';
            const newHeight = Math.min(textareaRef.current.scrollHeight, 200);
            textareaRef.current.style.height = `${newHeight}px`;
            textareaRef.current.style.overflowY = textareaRef.current.scrollHeight > 200 ? 'auto' : 'hidden';
        }
    };

    const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault(); 
            if (isLoading) {
                handleInject();
            } else {
                handleSend();
            }
        }
    };

    const handleStopAgent = () => {
        vscode.postMessage({ type: 'stop_agent' });
        setIsLoading(false);
        setIsPaused(false);
        setCurrentThought("");
        setIsReflecting(false);
        setMessages(prev => [...prev, { role: 'error', content: '🛑 Agent task forcefully aborted.' }]);
    };

    const handleToggleAutoApprove = () => {
        const newState = !isAutoApprove;
        setIsAutoApprove(newState);
        
        // Send the message to the VS Code extension host
        vscode.postMessage({
            command: 'toggleAutoApprove',
            enabled: newState
        });
    };

    const handleReasoningChange = (e: React.ChangeEvent<HTMLSelectElement>) => {
        const val = e.target.value;
        setReasoningEffort(val);
        vscode.postMessage({
            command: 'setReasoningEffort',
            reasoning_effort: val
        });
    };

    return (
        <div style={{ display: 'flex', flexDirection: 'column', height: '100vh', padding: '10px', boxSizing: 'border-box' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', paddingBottom: '10px' }}>
                <button onClick={() => setIsHistoryOpen(!isHistoryOpen)}>📜 History</button>
                <button onClick={handleNewChat}>➕ New Chat</button>
            </div>

            {isHistoryOpen && (
                <div style={{ position: 'absolute', top: 0, left: 0, right: 0, bottom: 0, background: 'var(--vscode-editor-background)', zIndex: 10, padding: '10px', display: 'flex', flexDirection: 'column' }}>
                    <button onClick={() => setIsHistoryOpen(false)} style={{ alignSelf: 'flex-end' }}>❌ Close</button>
                    <input 
                        type="text" 
                        placeholder="Search history..." 
                        value={searchQuery} 
                        onChange={(e) => setSearchQuery(e.target.value)} 
                        style={{ margin: '10px 0', padding: '5px' }}
                    />
                    <div style={{ overflowY: 'auto', flex: 1 }}>
                        {isLoadingHistory && sessions.length === 0 ? (
                            <div style={{ textAlign: 'center', marginTop: '2rem', opacity: 0.7 }}>
                                ⏳ Loading history...
                            </div>
                        ) : sessions.length === 0 ? (
                            <div style={{ textAlign: 'center', marginTop: '2rem', opacity: 0.5 }}>
                                No past sessions found.
                            </div>
                        ) : (
                            sessions.map(s => (
                                <div 
                                    key={s.id} 
                                    onClick={() => loadSession(s)} 
                                    style={{ padding: '10px', borderBottom: '1px solid gray', cursor: 'pointer', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}
                                >
                                    <div>
                                        <strong>{s.title}</strong>
                                        <div style={{ fontSize: '10px', opacity: 0.7 }}>{new Date(s.timestamp).toLocaleString()}</div>
                                    </div>
                                    <button 
                                        title="Delete session"
                                        onClick={(e) => {
                                            e.stopPropagation();
                                            vscode.postMessage({ command: 'deleteHistory', sessionId: s.id });
                                            if (s.id === currentSessionId) {
                                                handleNewChat();
                                            }
                                        }}
                                        style={{ background: 'transparent', border: 'none', cursor: 'pointer', fontSize: '14px' }}
                                    >
                                        🗑️
                                    </button>
                                </div>
                            ))
                        )}
                    </div>
                </div>
            )}

            <div 
                ref={scrollContainerRef}
                onScroll={handleScroll}
                style={{ flex: 1, overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: '10px', paddingBottom: '10px' }}
            >
                {messages.length === 0 && (
                    <div style={{ opacity: 0.5, textAlign: 'center', marginTop: '2rem' }}>
                        How can I help you today?
                    </div>
                )}
                {messages.map((msg, i) => (
                    msg.role === 'thought' ? (
                        <div key={i} style={{
                            alignSelf: 'flex-start', 
                            opacity: 0.7, 
                            fontStyle: 'italic', 
                            padding: '4px 12px',
                            fontSize: '0.9em',
                            whiteSpace: 'pre-wrap',
                            wordWrap: 'break-word'
                        }}>
                            {msg.content}
                        </div>
                    ) : (
                        <div key={i} style={{
                            padding: '8px 12px', 
                            borderRadius: '6px',
                            backgroundColor: msg.role === 'user' ? 'var(--vscode-button-background)' : 'var(--vscode-editor-inactiveSelectionBackground)',
                            color: msg.role === 'user' ? 'var(--vscode-button-foreground)' : 'var(--vscode-editor-foreground)',
                            alignSelf: msg.role === 'user' ? 'flex-end' : 'flex-start',
                            maxWidth: '90%',
                            whiteSpace: 'pre-wrap',
                            wordWrap: 'break-word'
                        }}>
                            {msg.role === 'error' ? '❌ ' : ''}{msg.content}
                        </div>
                    )
                ))}
                
                {isLoading && !isReflecting && (
                    <div style={{ alignSelf: 'flex-start', opacity: 0.7, fontStyle: 'italic', padding: '8px 12px' }}>
                        <span className="spinner">⚙️</span> {currentThought || "Thinking..."}
                    </div>
                )}

                {isReflecting && (
                    <div style={{ 
                        alignSelf: 'flex-start', 
                        borderLeft: '3px solid #d97706', 
                        padding: '8px 12px', 
                        opacity: 0.9,
                        backgroundColor: 'rgba(217, 119, 6, 0.1)',
                        borderRadius: '0 4px 4px 0',
                        fontSize: '0.9em'
                    }}>
                        🔍 <i>{reflectionText || "Agent is evaluating the roadmap..."}</i>
                    </div>
                )}
            </div>

            {isPaused && (
                <div style={{ display: 'flex', gap: '10px', padding: '10px', backgroundColor: 'var(--vscode-editor-inactiveSelectionBackground)', borderRadius: '4px' }}>
                    <button onClick={() => {
                        setIsPaused(false);
                        setIsLoading(true);
                        vscode.postMessage({ command: 'resume_task', mode: 'continue', autoApprove: isAutoApprove });
                    }}>🔄 Continue (+25 steps)</button>
                    
                    <button onClick={() => {
                        setIsPaused(false);
                        setIsLoading(true);
                        vscode.postMessage({ command: 'resume_task', mode: 'unhinged', autoApprove: isAutoApprove });
                    }} style={{ backgroundColor: '#d97706', color: 'white', border: 'none' }}>🔥 Unhinge (Infinite)</button>
                    
                    <button onClick={() => setIsPaused(false)}>🛑 Abort</button>
                </div>
            )}
            
            <div style={{ display: 'flex', gap: '8px', paddingTop: '10px', borderTop: '1px solid var(--vscode-widget-border)', alignItems: 'flex-end' }}>
                <button 
                    onClick={handleToggleAutoApprove}
                    title={isAutoApprove ? "Auto-Approve is ON. The agent will not ask for permission." : "Auto-Approve is OFF. The agent will pause for permission."}
                    style={{
                        padding: '6px 12px',
                        backgroundColor: isAutoApprove ? 'var(--vscode-testing-iconPassed)' : 'var(--vscode-button-secondaryBackground)',
                        color: isAutoApprove ? '#fff' : 'var(--vscode-button-secondaryForeground)',
                        border: '1px solid var(--vscode-widget-border)',
                        cursor: 'pointer',
                        display: 'flex',
                        alignItems: 'center',
                        gap: '6px',
                        borderRadius: '4px',
                        fontWeight: 'bold',
                        marginBottom: '8px'
                    }}
                >
                    {isAutoApprove ? '⚡ Auto-Approve: ON' : '🛡️ Auto-Approve: OFF'}
                </button>
                <select
                    title="Reasoning effort (live override for local Ollama)"
                    value={reasoningEffort}
                    onChange={handleReasoningChange}
                    style={{
                        padding: '2px 6px',
                        fontSize: '11px',
                        backgroundColor: 'var(--vscode-dropdown-background)',
                        color: 'var(--vscode-dropdown-foreground)',
                        border: '1px solid var(--vscode-dropdown-border)',
                        borderRadius: '3px',
                    }}
                >
                    <option value="">Think: Auto</option>
                    <option value="none">Think: Off</option>
                    <option value="low">Think: Low</option>
                    <option value="medium">Think: Med</option>
                    <option value="high">Think: High</option>
                    <option value="xhigh">Think: Max</option>
                </select>
            </div>
                
            <div style={{ display: 'flex', gap: '8px', paddingTop: '10px', alignItems: 'flex-end' }}>
                <textarea 
                    ref={textareaRef}
                    value={input}
                    onChange={handleInputChange}
                    onKeyDown={handleKeyDown}
                    placeholder="Ask the agent... (Shift+Enter for new line)" 
                    rows={1}
                    style={{ 
                        flex: 1, 
                        padding: '8px', 
                        backgroundColor: 'var(--vscode-input-background)', 
                        color: 'var(--vscode-input-foreground)', 
                        border: '1px solid var(--vscode-input-border)', 
                        outline: 'none',
                        resize: 'none',
                        overflowY: 'hidden',
                        fontFamily: 'inherit',
                        minHeight: '18px',
                        maxHeight: '200px',
                        borderRadius: '2px'
                    }}
                />
                
                {isLoading ? (
                    <>
                        {input.trim() && (
                            <button 
                                onClick={handleInject}
                                style={{ padding: '8px 12px', backgroundColor: '#d97706', color: 'white', border: 'none', cursor: 'pointer', marginBottom: '2px', borderRadius: '2px', marginRight: '4px' }}
                            >
                                ⚡ Inject
                            </button>
                        )}
                        <button 
                            onClick={handleStopAgent}
                            style={{ padding: '8px 12px', backgroundColor: '#d32f2f', color: 'white', border: 'none', cursor: 'pointer', marginBottom: '2px', borderRadius: '2px' }}
                        >
                            🛑 Stop
                        </button>
                    </>
                ) : (
                    <button 
                        onClick={handleSend}
                        disabled={!input.trim()}
                        style={{ padding: '8px 12px', backgroundColor: 'var(--vscode-button-background)', color: 'var(--vscode-button-foreground)', border: 'none', cursor: !input.trim() ? 'not-allowed' : 'pointer', marginBottom: '2px', borderRadius: '2px' }}
                    >
                        Send
                    </button>
                )}
            </div>
        </div>
    );
};
