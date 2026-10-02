#include "widget/wdjplusaisidebar.h"

#include <QDockWidget>
#include <QFrame>
#include <QHBoxLayout>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLabel>
#include <QLineEdit>
#include <QNetworkAccessManager>
#include <QNetworkProxy>
#include <QNetworkReply>
#include <QNetworkRequest>
#include <QPushButton>
#include <QScrollBar>
#include <QStyle>
#include <QTextBlockFormat>
#include <QTextBrowser>
#include <QTextCharFormat>
#include <QTextCursor>
#include <QTextDocument>
#include <QVBoxLayout>
#include <QtDebug>
#include <algorithm>
#include <cmath>
#include <utility>

#include "moc_wdjplusaisidebar.cpp"

namespace {

constexpr int kDefaultPort = 8737;
constexpr int kPollIntervalMs = 500;
constexpr int kStateRequestTimeoutMs = 2000;
constexpr int kPostRequestTimeoutMs = 30000;
constexpr int kMaxChatBlocks = 1000;

// Colors follow the dark LateNight (PaleMoon) default skin.
constexpr char kSidebarStyleSheet[] = R"(
WDjPlusAiSidebar {
  background-color: #151517;
}
WDjPlusAiSidebar QLabel {
  color: #d2d2d2;
}
QLabel#DjPlusAiHeader {
  color: #8a8a8a;
  font-weight: bold;
  padding-top: 6px;
}
QLabel#DjPlusAiDim {
  color: #8a8a8a;
}
QLabel#DjPlusAiTrack {
  font-weight: bold;
}
QLabel#DjPlusAiStatus {
  padding: 5px 6px;
  border-radius: 3px;
}
QLabel#DjPlusAiStatus[state="offline"] {
  background-color: #b24c12;
  color: #ffffff;
}
QLabel#DjPlusAiStatus[state="warning"] {
  background-color: #3b3320;
  color: #e8cf8f;
}
QLabel#DjPlusAiStatus[state="ok"] {
  background-color: #1b2a14;
  color: #8fd16a;
}
QFrame#DjPlusAiCard {
  background-color: #1e1e20;
  border: 1px solid #2c2c2e;
  border-radius: 4px;
}
WDjPlusAiSidebar QPushButton {
  background-color: #292929;
  color: #d2d2d2;
  border: 1px solid #3a3a3c;
  border-radius: 3px;
  padding: 4px 10px;
}
WDjPlusAiSidebar QPushButton:hover {
  background-color: #333336;
}
WDjPlusAiSidebar QPushButton:pressed {
  background-color: #1e1e20;
}
WDjPlusAiSidebar QPushButton:disabled {
  color: #585858;
  border-color: #2c2c2e;
}
QPushButton#DjPlusAiAutopilot:checked {
  background-color: #236b00;
  border-color: #2f8f00;
  color: #ffffff;
}
QPushButton#DjPlusAiStop {
  background-color: #6b1d1d;
  border-color: #8a2626;
  color: #ffffff;
}
QPushButton#DjPlusAiStop:hover {
  background-color: #7f2424;
}
QPushButton#DjPlusAiDoIt,
QPushButton#DjPlusAiSend {
  background-color: #146674;
  border-color: #257b82;
  color: #ffffff;
}
QPushButton#DjPlusAiDoIt:hover,
QPushButton#DjPlusAiSend:hover {
  background-color: #197a8a;
}
QPushButton#DjPlusAiStop:disabled,
QPushButton#DjPlusAiDoIt:disabled,
QPushButton#DjPlusAiSend:disabled {
  background-color: #292929;
  border-color: #2c2c2e;
  color: #585858;
}
WDjPlusAiSidebar QTextBrowser,
WDjPlusAiSidebar QLineEdit {
  background-color: #0f0f0f;
  color: #d2d2d2;
  border: 1px solid #2c2c2e;
  border-radius: 3px;
  selection-background-color: #257b82;
}
WDjPlusAiSidebar QLineEdit {
  padding: 4px;
}
WDjPlusAiSidebar QLineEdit:focus {
  border-color: #257b82;
}
)";

constexpr char kDockStyleSheet[] = R"(
QDockWidget#DjPlusAiSidebarDock {
  color: #d2d2d2;
}
QDockWidget#DjPlusAiSidebarDock::title {
  background-color: #222224;
  padding: 5px;
}
)";

QUrl sidebarBaseUrl() {
    int port = kDefaultPort;
    const QByteArray portEnv = qgetenv("DJPLUSAI_SIDEBAR_PORT").trimmed();
    if (!portEnv.isEmpty()) {
        bool ok = false;
        const int envPort = portEnv.toInt(&ok);
        if (ok && envPort > 0 && envPort <= 65535) {
            port = envPort;
        } else {
            qWarning() << "DJ+AI sidebar: ignoring invalid DJPLUSAI_SIDEBAR_PORT" << portEnv;
        }
    }
    QUrl url;
    url.setScheme(QStringLiteral("http"));
    url.setHost(QStringLiteral("127.0.0.1"));
    url.setPort(port);
    return url;
}

QLabel* makeLabel(const QString& objectName, QWidget* pParent) {
    auto* pLabel = new QLabel(pParent);
    pLabel->setObjectName(objectName);
    // Track names and chat text come from outside, never interpret them as HTML.
    pLabel->setTextFormat(Qt::PlainText);
    pLabel->setWordWrap(true);
    return pLabel;
}

QLabel* makeHeader(const QString& text, QWidget* pParent) {
    QLabel* pLabel = makeLabel(QStringLiteral("DjPlusAiHeader"), pParent);
    pLabel->setText(text);
    return pLabel;
}

/// "m:ss" for a non-negative number of whole seconds.
QString formatSeconds(qint64 seconds) {
    return QStringLiteral("%1:%2").arg(seconds / 60).arg(seconds % 60, 2, 10, QChar('0'));
}

QString formatPosition(const QJsonValue& value) {
    if (!value.isDouble()) {
        return QStringLiteral("-:--");
    }
    return formatSeconds(static_cast<qint64>(std::floor(std::max(0.0, value.toDouble()))));
}

QString formatRemaining(const QJsonValue& value) {
    if (!value.isDouble()) {
        return QStringLiteral("-:--");
    }
    return QStringLiteral("-") +
            formatSeconds(static_cast<qint64>(std::ceil(std::max(0.0, value.toDouble()))));
}

QString jsonToText(const QJsonValue& value) {
    if (value.isString()) {
        return value.toString();
    }
    if (value.isDouble()) {
        return QString::number(value.toDouble());
    }
    return QString();
}

bool isTruthy(const QJsonValue& value) {
    switch (value.type()) {
    case QJsonValue::Bool:
        return value.toBool();
    case QJsonValue::Double:
        return value.toDouble() != 0.0;
    case QJsonValue::String:
        return !value.toString().isEmpty();
    case QJsonValue::Array:
        return !value.toArray().isEmpty();
    case QJsonValue::Object:
        return !value.toObject().isEmpty();
    default:
        return false;
    }
}

QString artistTitle(const QJsonObject& track) {
    const QString artist = track.value(QStringLiteral("artist")).toString();
    const QString title = track.value(QStringLiteral("title")).toString();
    if (artist.isEmpty()) {
        return title;
    }
    if (title.isEmpty()) {
        return artist;
    }
    return artist + QStringLiteral(" - ") + title;
}

/// Extracts the message of an {"error": "..."} response, if any.
QString errorFromResponse(const QByteArray& data) {
    const QJsonDocument doc = QJsonDocument::fromJson(data);
    if (!doc.isObject()) {
        return QString();
    }
    const QJsonValue error = doc.object().value(QStringLiteral("error"));
    if (error.isUndefined() || error.isNull()) {
        return QString();
    }
    const QString text = jsonToText(error);
    return text.isEmpty() ? QStringLiteral("unknown error") : text;
}

} // namespace

WDjPlusAiSidebar::WDjPlusAiSidebar(QWidget* pParent)
        : QWidget(pParent),
          m_pNetwork(new QNetworkAccessManager(this)),
          m_baseUrl(sidebarBaseUrl()),
          m_reachable(false),
          m_lastChatSeq(-1),
          m_preferredWidth(0) {
    // djplusai always runs on this machine, never route it through a proxy.
    m_pNetwork->setProxy(QNetworkProxy::NoProxy);

    m_pollTimer.setInterval(kPollIntervalMs);
    connect(&m_pollTimer, &QTimer::timeout, this, &WDjPlusAiSidebar::slotPoll);

    setupUi();
    setStatus(tr("Connecting to djplusai..."), "warning");
}

WDjPlusAiSidebar::~WDjPlusAiSidebar() {
    m_pollTimer.stop();
    // Aborting emits finished(). Make sure no reply calls back into this
    // half-destroyed object when the network manager is deleted.
    const QList<QNetworkReply*> replies = m_pNetwork->findChildren<QNetworkReply*>();
    for (QNetworkReply* pReply : replies) {
        pReply->disconnect(this);
        pReply->abort();
    }
}

// static
QDockWidget* WDjPlusAiSidebar::createDockWidget(QWidget* pParent, int preferredWidth) {
    auto* pDock = new QDockWidget(tr("DJ+AI"), pParent);
    pDock->setObjectName(QStringLiteral("DjPlusAiSidebarDock"));
    pDock->setAllowedAreas(Qt::LeftDockWidgetArea | Qt::RightDockWidgetArea);
    pDock->setFeatures(QDockWidget::DockWidgetClosable |
            QDockWidget::DockWidgetMovable |
            QDockWidget::DockWidgetFloatable);
    pDock->setStyleSheet(QLatin1String(kDockStyleSheet));
    auto* pSidebar = new WDjPlusAiSidebar(pDock);
    pSidebar->m_preferredWidth = preferredWidth;
    pDock->setWidget(pSidebar);
    return pDock;
}

QSize WDjPlusAiSidebar::sizeHint() const {
    // The dock area uses this for the initial width of the dock.
    QSize size = QWidget::sizeHint();
    size.setWidth(std::max(m_preferredWidth, minimumWidth()));
    return size;
}

void WDjPlusAiSidebar::setupUi() {
    setObjectName(QStringLiteral("DjPlusAiSidebar"));
    setAttribute(Qt::WA_StyledBackground, true);
    setStyleSheet(QLatin1String(kSidebarStyleSheet));
    setMinimumWidth(220);

    auto* pLayout = new QVBoxLayout(this);
    pLayout->setContentsMargins(8, 8, 8, 8);
    pLayout->setSpacing(4);

    m_pStatusLabel = makeLabel(QStringLiteral("DjPlusAiStatus"), this);
    pLayout->addWidget(m_pStatusLabel);

    // DECKS
    pLayout->addWidget(makeHeader(tr("DECKS"), this));
    m_pDecksLayout = new QVBoxLayout();
    m_pDecksLayout->setSpacing(1);
    m_pNoDecksLabel = makeLabel(QStringLiteral("DjPlusAiDim"), this);
    m_pNoDecksLabel->setText(tr("No tracks loaded"));
    m_pDecksLayout->addWidget(m_pNoDecksLabel);
    pLayout->addLayout(m_pDecksLayout);

    // UP NEXT
    pLayout->addWidget(makeHeader(tr("UP NEXT"), this));
    m_pUpNextTitle = makeLabel(QStringLiteral("DjPlusAiTrack"), this);
    m_pUpNextWhy = makeLabel(QStringLiteral("DjPlusAiDim"), this);
    pLayout->addWidget(m_pUpNextTitle);
    pLayout->addWidget(m_pUpNextWhy);
    updateUpNext(QJsonValue());

    // SUGGESTIONS
    pLayout->addWidget(makeHeader(tr("SUGGESTIONS"), this));
    m_pSuggestionsLayout = new QVBoxLayout();
    m_pSuggestionsLayout->setSpacing(4);
    m_pNoSuggestionsLabel = makeLabel(QStringLiteral("DjPlusAiDim"), this);
    m_pNoSuggestionsLabel->setText(tr("No suggestions right now"));
    m_pSuggestionsLayout->addWidget(m_pNoSuggestionsLabel);
    pLayout->addLayout(m_pSuggestionsLayout);

    // Buttons
    auto* pButtonRow = new QHBoxLayout();
    pButtonRow->setContentsMargins(0, 6, 0, 0);
    m_pAutopilotButton = new QPushButton(this);
    m_pAutopilotButton->setObjectName(QStringLiteral("DjPlusAiAutopilot"));
    m_pAutopilotButton->setCheckable(true);
    m_pAutopilotButton->setToolTip(tr("Let the AI DJ pick and mix the next tracks"));
    setAutopilotOn(false);
    connect(m_pAutopilotButton,
            &QPushButton::clicked,
            this,
            &WDjPlusAiSidebar::slotAutopilotClicked);
    m_pStopButton = new QPushButton(tr("Stop all"), this);
    m_pStopButton->setObjectName(QStringLiteral("DjPlusAiStop"));
    m_pStopButton->setToolTip(tr("Stop everything the AI DJ is doing"));
    connect(m_pStopButton, &QPushButton::clicked, this, &WDjPlusAiSidebar::slotStopAll);
    pButtonRow->addWidget(m_pAutopilotButton, 1);
    pButtonRow->addWidget(m_pStopButton, 1);
    pLayout->addLayout(pButtonRow);

    // CHAT
    pLayout->addWidget(makeHeader(tr("CHAT"), this));
    m_pChatLog = new QTextBrowser(this);
    m_pChatLog->setObjectName(QStringLiteral("DjPlusAiChatLog"));
    m_pChatLog->setOpenLinks(false);
    m_pChatLog->setMinimumHeight(120);
    m_pChatLog->document()->setMaximumBlockCount(kMaxChatBlocks);
    pLayout->addWidget(m_pChatLog, 1);

    m_pBusyLabel = makeLabel(QStringLiteral("DjPlusAiDim"), this);
    m_pBusyLabel->setText(tr("DJ is thinking..."));
    m_pBusyLabel->hide();
    pLayout->addWidget(m_pBusyLabel);

    auto* pInputRow = new QHBoxLayout();
    m_pChatInput = new QLineEdit(this);
    m_pChatInput->setPlaceholderText(tr("Ask the DJ..."));
    m_pSendButton = new QPushButton(tr("Send"), this);
    m_pSendButton->setObjectName(QStringLiteral("DjPlusAiSend"));
    connect(m_pChatInput, &QLineEdit::returnPressed, this, &WDjPlusAiSidebar::slotSendChat);
    connect(m_pSendButton, &QPushButton::clicked, this, &WDjPlusAiSidebar::slotSendChat);
    pInputRow->addWidget(m_pChatInput, 1);
    pInputRow->addWidget(m_pSendButton);
    pLayout->addLayout(pInputRow);

    // Actions are enabled once djplusai answers, see setReachable().
    m_pAutopilotButton->setEnabled(false);
    m_pStopButton->setEnabled(false);
    m_pSendButton->setEnabled(false);
}

void WDjPlusAiSidebar::showEvent(QShowEvent* pEvent) {
    QWidget::showEvent(pEvent);
    if (!m_pollTimer.isActive()) {
        m_pollTimer.start();
        slotPoll();
    }
}

void WDjPlusAiSidebar::hideEvent(QHideEvent* pEvent) {
    // Don't poll while nobody can see the sidebar.
    m_pollTimer.stop();
    QWidget::hideEvent(pEvent);
}

void WDjPlusAiSidebar::slotPoll() {
    if (m_pStateReply) {
        if (m_stateRequestAge.elapsed() < kStateRequestTimeoutMs) {
            // Still waiting for the previous answer.
            return;
        }
        // Timed out. abort() emits finished(), which marks us unreachable.
        m_pStateReply->abort();
    }
    QUrl url = m_baseUrl;
    url.setPath(QStringLiteral("/api/state"));
    QNetworkReply* pReply = m_pNetwork->get(QNetworkRequest(url));
    m_pStateReply = pReply;
    m_stateRequestAge.start();
    connect(pReply, &QNetworkReply::finished, this, [this, pReply]() {
        onStateReplyFinished(pReply);
    });
}

void WDjPlusAiSidebar::onStateReplyFinished(QNetworkReply* pReply) {
    pReply->deleteLater();
    if (m_pStateReply == pReply) {
        m_pStateReply.clear();
    }
    if (pReply->error() != QNetworkReply::NoError) {
        setReachable(false);
        return;
    }
    QJsonParseError parseError;
    const QJsonDocument doc = QJsonDocument::fromJson(pReply->readAll(), &parseError);
    if (parseError.error != QJsonParseError::NoError || !doc.isObject()) {
        qWarning() << "DJ+AI sidebar: invalid /api/state response" << parseError.errorString();
        setReachable(false);
        return;
    }
    setReachable(true);
    applyState(doc.object());
}

QNetworkReply* WDjPlusAiSidebar::post(const QString& path, const QJsonObject& body) {
    QUrl url = m_baseUrl;
    url.setPath(path);
    QNetworkRequest request(url);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
#if QT_VERSION >= QT_VERSION_CHECK(5, 15, 0)
    request.setTransferTimeout(kPostRequestTimeoutMs);
#endif
    QNetworkReply* pReply = m_pNetwork->post(
            request, QJsonDocument(body).toJson(QJsonDocument::Compact));
    connect(pReply, &QNetworkReply::finished, this, [this, pReply, path]() {
        pReply->deleteLater();
        // An HTTP error status may still carry an {"error": "..."} body.
        QString error = errorFromResponse(pReply->readAll());
        if (error.isEmpty() && pReply->error() != QNetworkReply::NoError) {
            error = m_reachable ? pReply->errorString()
                                : tr("djplusai is not running. Start it with: djplusai serve");
        }
        if (!error.isEmpty()) {
            appendChatLine(QStringLiteral("error"), path + QStringLiteral(": ") + error);
        }
        // Show the effect of the action right away.
        slotPoll();
    });
    return pReply;
}

void WDjPlusAiSidebar::setStatus(const QString& text, const char* pState) {
    m_pStatusLabel->setText(text);
    if (m_pStatusLabel->property("state").toString() != QLatin1String(pState)) {
        m_pStatusLabel->setProperty("state", QLatin1String(pState));
        // Re-evaluate the [state="..."] style sheet selectors.
        m_pStatusLabel->style()->unpolish(m_pStatusLabel);
        m_pStatusLabel->style()->polish(m_pStatusLabel);
    }
}

void WDjPlusAiSidebar::setReachable(bool reachable) {
    if (!reachable) {
        setStatus(tr("Start djplusai: djplusai serve"), "offline");
    }
    if (reachable == m_reachable) {
        return;
    }
    m_reachable = reachable;
    m_pAutopilotButton->setEnabled(reachable);
    m_pStopButton->setEnabled(reachable);
    m_pSendButton->setEnabled(reachable);
    if (!reachable) {
        // Don't show stale information while djplusai is gone.
        updateDecks(QJsonArray());
        updateUpNext(QJsonValue());
        updateSuggestions(QJsonArray());
        m_pBusyLabel->hide();
    }
}

void WDjPlusAiSidebar::setAutopilotOn(bool on) {
    m_pAutopilotButton->setChecked(on);
    m_pAutopilotButton->setText(on ? tr("Autopilot: ON") : tr("Autopilot: OFF"));
}

void WDjPlusAiSidebar::applyState(const QJsonObject& state) {
    if (state.value(QStringLiteral("connected")).toBool()) {
        setStatus(tr("Connected to djplusai"), "ok");
    } else {
        setStatus(tr("djplusai is running but not connected to Mixxx"), "warning");
    }
    updateDecks(state.value(QStringLiteral("decks")).toArray());
    updateUpNext(state.value(QStringLiteral("up_next")));
    // Don't flip the toggle back while our own change is still on its way.
    if (!m_pAutopilotReply) {
        setAutopilotOn(state.value(QStringLiteral("autopilot"))
                        .toObject()
                        .value(QStringLiteral("on"))
                        .toBool());
    }
    updateSuggestions(state.value(QStringLiteral("suggestions")).toArray());
    updateChat(state.value(QStringLiteral("chat")).toArray());
    m_pBusyLabel->setVisible(state.value(QStringLiteral("busy")).toBool());
}

void WDjPlusAiSidebar::updateDecks(const QJsonArray& decks) {
    QList<QJsonObject> loadedDecks;
    for (const QJsonValue& value : decks) {
        const QJsonObject deck = value.toObject();
        if (!artistTitle(deck).isEmpty()) {
            loadedDecks.append(deck);
        }
    }

    while (m_deckRows.size() > loadedDecks.size()) {
        const DeckRow row = m_deckRows.takeLast();
        delete row.pTitle;
        delete row.pInfo;
    }
    while (m_deckRows.size() < loadedDecks.size()) {
        DeckRow row;
        row.pTitle = makeLabel(QStringLiteral("DjPlusAiTrack"), this);
        row.pInfo = makeLabel(QStringLiteral("DjPlusAiDim"), this);
        m_pDecksLayout->addWidget(row.pTitle);
        m_pDecksLayout->addWidget(row.pInfo);
        m_deckRows.append(row);
    }
    m_pNoDecksLabel->setVisible(loadedDecks.isEmpty());

    for (int i = 0; i < loadedDecks.size(); ++i) {
        const QJsonObject& deck = loadedDecks.at(i);
        const bool playing = deck.value(QStringLiteral("playing")).toBool();
        // U+25B6 play triangle, U+2016 double vertical line (paused)
        const QString playIcon(playing ? QChar(0x25B6) : QChar(0x2016));
        m_deckRows[i].pTitle->setText(QStringLiteral("D%1 %2 %3")
                        .arg(jsonToText(deck.value(QStringLiteral("deck"))),
                                playIcon,
                                artistTitle(deck)));

        // U+00B7 middle dot
        const QString separator = QStringLiteral(" ") + QChar(0x00B7) + QStringLiteral(" ");
        QString info = formatPosition(deck.value(QStringLiteral("position_s"))) +
                QStringLiteral(" / ") +
                formatRemaining(deck.value(QStringLiteral("remaining_s")));
        const QJsonValue bpm = deck.value(QStringLiteral("bpm"));
        if (bpm.isDouble() && bpm.toDouble() > 0) {
            info += separator + QString::number(bpm.toDouble(), 'f', 1) + QStringLiteral(" BPM");
        }
        if (isTruthy(deck.value(QStringLiteral("loop")))) {
            info += separator + tr("loop");
        }
        m_deckRows[i].pInfo->setText(info);
    }
}

void WDjPlusAiSidebar::updateUpNext(const QJsonValue& upNext) {
    const QJsonObject track = upNext.toObject();
    const QString text = artistTitle(track);
    if (text.isEmpty()) {
        m_pUpNextTitle->setText(tr("Nothing queued"));
        m_pUpNextWhy->hide();
        return;
    }
    m_pUpNextTitle->setText(text);
    const QString why = jsonToText(track.value(QStringLiteral("why")));
    m_pUpNextWhy->setText(why);
    m_pUpNextWhy->setVisible(!why.isEmpty());
}

void WDjPlusAiSidebar::updateSuggestions(const QJsonArray& suggestions) {
    bool sameCards = suggestions.size() == m_suggestionCards.size();
    for (int i = 0; sameCards && i < suggestions.size(); ++i) {
        sameCards = suggestions.at(i).toObject().value(QStringLiteral("id")) ==
                m_suggestionCards.at(i).id;
    }

    // Only rebuild the cards when the set of suggestions changes, so a
    // button doesn't vanish under the mouse cursor on every poll.
    if (!sameCards) {
        for (const SuggestionCard& card : std::as_const(m_suggestionCards)) {
            delete card.pFrame;
        }
        m_suggestionCards.clear();

        for (const QJsonValue& value : suggestions) {
            SuggestionCard card;
            card.id = value.toObject().value(QStringLiteral("id"));
            auto* pFrame = new QFrame(this);
            pFrame->setObjectName(QStringLiteral("DjPlusAiCard"));
            card.pFrame = pFrame;

            auto* pCardLayout = new QVBoxLayout(pFrame);
            pCardLayout->setContentsMargins(8, 6, 8, 6);
            pCardLayout->setSpacing(2);

            auto* pTopRow = new QHBoxLayout();
            card.pName = makeLabel(QStringLiteral("DjPlusAiTrack"), pFrame);
            card.pCountdown = makeLabel(QStringLiteral("DjPlusAiDim"), pFrame);
            card.pCountdown->setWordWrap(false);
            card.pCountdown->setAlignment(Qt::AlignRight | Qt::AlignTop);
            pTopRow->addWidget(card.pName, 1);
            pTopRow->addWidget(card.pCountdown);
            pCardLayout->addLayout(pTopRow);

            card.pIncoming = makeLabel(QString(), pFrame);
            card.pWhy = makeLabel(QStringLiteral("DjPlusAiDim"), pFrame);
            pCardLayout->addWidget(card.pIncoming);
            pCardLayout->addWidget(card.pWhy);

            card.pDoIt = new QPushButton(tr("Do it"), pFrame);
            card.pDoIt->setObjectName(QStringLiteral("DjPlusAiDoIt"));
            card.pDoIt->setEnabled(m_reachable);
            auto* pButtonRow = new QHBoxLayout();
            pButtonRow->addStretch(1);
            pButtonRow->addWidget(card.pDoIt);
            pCardLayout->addLayout(pButtonRow);

            const QJsonValue id = card.id;
            QPointer<QPushButton> pDoIt = card.pDoIt;
            connect(card.pDoIt, &QPushButton::clicked, this, [this, id, pDoIt]() {
                pDoIt->setEnabled(false);
                QJsonObject body;
                body.insert(QStringLiteral("id"), id);
                QNetworkReply* pReply = post(QStringLiteral("/api/idea"), body);
                connect(pReply, &QNetworkReply::finished, this, [pDoIt]() {
                    if (pDoIt) {
                        pDoIt->setEnabled(true);
                    }
                });
            });

            m_pSuggestionsLayout->addWidget(pFrame);
            m_suggestionCards.append(card);
        }
    }
    m_pNoSuggestionsLabel->setVisible(m_suggestionCards.isEmpty());

    for (int i = 0; i < m_suggestionCards.size(); ++i) {
        const QJsonObject suggestion = suggestions.at(i).toObject();
        const SuggestionCard& card = m_suggestionCards.at(i);
        card.pName->setText(jsonToText(suggestion.value(QStringLiteral("name"))));

        const QJsonValue incomingValue = suggestion.value(QStringLiteral("incoming"));
        const QString incoming = incomingValue.isObject()
                ? artistTitle(incomingValue.toObject())
                : jsonToText(incomingValue);
        // U+2192 rightwards arrow
        card.pIncoming->setText(QChar(0x2192) + QStringLiteral(" ") + incoming);
        card.pIncoming->setVisible(!incoming.isEmpty());

        const QString why = jsonToText(suggestion.value(QStringLiteral("why")));
        card.pWhy->setText(why);
        card.pWhy->setVisible(!why.isEmpty());

        const QJsonValue inSeconds = suggestion.value(QStringLiteral("in_s"));
        if (inSeconds.isDouble()) {
            const auto seconds = static_cast<qint64>(std::ceil(inSeconds.toDouble()));
            card.pCountdown->setText(seconds > 0
                            ? tr("in %1s").arg(seconds)
                            : tr("now"));
            card.pCountdown->show();
        } else {
            card.pCountdown->hide();
        }
    }
}

void WDjPlusAiSidebar::updateChat(const QJsonArray& chat) {
    QList<QJsonObject> messages;
    messages.reserve(chat.size());
    qint64 maxSeq = -1;
    for (const QJsonValue& value : chat) {
        const QJsonObject message = value.toObject();
        const auto seq = static_cast<qint64>(message.value(QStringLiteral("seq")).toDouble(-1));
        maxSeq = std::max(maxSeq, seq);
        messages.append(message);
    }
    if (maxSeq < m_lastChatSeq) {
        // Sequence numbers went backwards, djplusai was restarted.
        m_pChatLog->clear();
        m_lastChatSeq = -1;
    }
    std::stable_sort(messages.begin(),
            messages.end(),
            [](const QJsonObject& a, const QJsonObject& b) {
                return a.value(QStringLiteral("seq")).toDouble(-1) <
                        b.value(QStringLiteral("seq")).toDouble(-1);
            });
    for (const QJsonObject& message : std::as_const(messages)) {
        const auto seq = static_cast<qint64>(message.value(QStringLiteral("seq")).toDouble(-1));
        if (seq <= m_lastChatSeq) {
            continue;
        }
        appendChatLine(message.value(QStringLiteral("role")).toString(),
                jsonToText(message.value(QStringLiteral("text"))));
        m_lastChatSeq = seq;
    }
}

void WDjPlusAiSidebar::appendChatLine(const QString& role, const QString& text) {
    QString label = role;
    QString labelColor = QStringLiteral("#d2d2d2");
    QString textStyle = QStringLiteral("color:#d2d2d2;");
    if (role == QLatin1String("you")) {
        label = tr("You");
        labelColor = QStringLiteral("#6fb7ff");
        textStyle = QStringLiteral("color:#ececec;");
    } else if (role == QLatin1String("dj")) {
        label = tr("DJ");
        labelColor = QStringLiteral("#8fd16a");
    } else if (role == QLatin1String("tool")) {
        labelColor = QStringLiteral("#7a7a7a");
        textStyle = QStringLiteral("color:#8a8a8a;font-family:monospace;");
    } else if (role == QLatin1String("info")) {
        labelColor = QStringLiteral("#c2b3a5");
        textStyle = QStringLiteral("color:#a8a8a8;font-style:italic;");
    } else if (role == QLatin1String("error")) {
        labelColor = QStringLiteral("#ff6b5b");
        textStyle = QStringLiteral("color:#ff8f80;");
    }
    QString body = text.toHtmlEscaped();
    body.replace(QChar('\n'), QStringLiteral("<br>"));
    const QString html = QStringLiteral(
            "<span style=\"color:%1;font-weight:bold;\">%2</span> "
            "<span style=\"%3\">%4</span>")
                                 .arg(labelColor, label.toHtmlEscaped(), textStyle, body);

    QScrollBar* pScrollBar = m_pChatLog->verticalScrollBar();
    const bool wasAtBottom = pScrollBar->value() >= pScrollBar->maximum() - 4;

    QTextCursor cursor(m_pChatLog->document());
    cursor.movePosition(QTextCursor::End);
    QTextBlockFormat blockFormat;
    blockFormat.setBottomMargin(4);
    if (m_pChatLog->document()->isEmpty()) {
        cursor.setBlockFormat(blockFormat);
    } else {
        cursor.insertBlock(blockFormat, QTextCharFormat());
    }
    cursor.insertHtml(html);

    if (wasAtBottom) {
        pScrollBar->setValue(pScrollBar->maximum());
    }
}

void WDjPlusAiSidebar::slotSendChat() {
    const QString text = m_pChatInput->text().trimmed();
    if (text.isEmpty() || !m_reachable) {
        return;
    }
    QJsonObject body;
    body.insert(QStringLiteral("text"), text);
    post(QStringLiteral("/api/chat"), body);
    m_pChatInput->clear();
}

void WDjPlusAiSidebar::slotAutopilotClicked(bool on) {
    setAutopilotOn(on);
    QJsonObject body;
    body.insert(QStringLiteral("on"), on);
    m_pAutopilotReply = post(QStringLiteral("/api/autopilot"), body);
}

void WDjPlusAiSidebar::slotStopAll() {
    post(QStringLiteral("/api/stop"), QJsonObject());
}
