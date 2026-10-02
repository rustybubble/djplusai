#pragma once

#include <QElapsedTimer>
#include <QJsonValue>
#include <QList>
#include <QPointer>
#include <QTimer>
#include <QUrl>
#include <QWidget>

class QDockWidget;
class QHideEvent;
class QJsonArray;
class QJsonObject;
class QLabel;
class QLineEdit;
class QNetworkAccessManager;
class QNetworkReply;
class QPushButton;
class QShowEvent;
class QTextBrowser;
class QVBoxLayout;

/// Sidebar for djplusai, an external app that lets an AI DJ Mixxx over MIDI.
///
/// Talks to the djplusai local HTTP API (http://127.0.0.1:8737 by default,
/// the port can be overridden with the DJPLUSAI_SIDEBAR_PORT environment
/// variable). While visible it polls GET /api/state and sends user actions
/// as POST requests. All requests are asynchronous, the GUI thread is never
/// blocked. The widget does not depend on any Mixxx internals.
class WDjPlusAiSidebar : public QWidget {
    Q_OBJECT
  public:
    explicit WDjPlusAiSidebar(QWidget* pParent = nullptr);
    ~WDjPlusAiSidebar() override;

    /// Creates a styled dock widget containing a new sidebar that initially
    /// asks for the given width.
    static QDockWidget* createDockWidget(QWidget* pParent, int preferredWidth);

    QSize sizeHint() const override;

  protected:
    void showEvent(QShowEvent* pEvent) override;
    void hideEvent(QHideEvent* pEvent) override;

  private slots:
    void slotPoll();
    void slotSendChat();
    void slotAutopilotClicked(bool on);
    void slotStopAll();

  private:
    struct DeckRow {
        QLabel* pTitle;
        QLabel* pInfo;
    };
    struct SuggestionCard {
        QJsonValue id;
        QWidget* pFrame;
        QLabel* pName;
        QLabel* pIncoming;
        QLabel* pWhy;
        QLabel* pCountdown;
        QPushButton* pDoIt;
    };

    void setupUi();
    QNetworkReply* post(const QString& path, const QJsonObject& body);
    void onStateReplyFinished(QNetworkReply* pReply);
    void setReachable(bool reachable);
    void setStatus(const QString& text, const char* pState);
    void setAutopilotOn(bool on);
    void applyState(const QJsonObject& state);
    void updateDecks(const QJsonArray& decks);
    void updateUpNext(const QJsonValue& upNext);
    void updateSuggestions(const QJsonArray& suggestions);
    void updateChat(const QJsonArray& chat);
    void appendChatLine(const QString& role, const QString& text);

    QNetworkAccessManager* m_pNetwork;
    const QUrl m_baseUrl;
    QTimer m_pollTimer;
    QPointer<QNetworkReply> m_pStateReply;
    QElapsedTimer m_stateRequestAge;
    QPointer<QNetworkReply> m_pAutopilotReply;
    bool m_reachable;
    qint64 m_lastChatSeq;
    int m_preferredWidth;

    QLabel* m_pStatusLabel;
    QVBoxLayout* m_pDecksLayout;
    QList<DeckRow> m_deckRows;
    QLabel* m_pNoDecksLabel;
    QLabel* m_pUpNextTitle;
    QLabel* m_pUpNextWhy;
    QVBoxLayout* m_pSuggestionsLayout;
    QList<SuggestionCard> m_suggestionCards;
    QLabel* m_pNoSuggestionsLabel;
    QPushButton* m_pAutopilotButton;
    QPushButton* m_pStopButton;
    QTextBrowser* m_pChatLog;
    QLabel* m_pBusyLabel;
    QLineEdit* m_pChatInput;
    QPushButton* m_pSendButton;
};
