#pragma once
#include <QAbstractListModel>
#include <QQmlEngine>

// Derives from a Qt type: qmltyperegistrar needs Qt's metatypes
// (--foreign-types) to describe the base class in the .qmltypes file.
class QmlCppForeignBase : public QAbstractListModel
{
    Q_OBJECT
    QML_ELEMENT

public:
    int rowCount(const QModelIndex &) const override { return 0; }
    QVariant data(const QModelIndex &, int) const override { return {}; }
};
