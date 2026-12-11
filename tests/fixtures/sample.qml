import QtQuick 2.15

Rectangle {
    id: root
    width: 100

    function area() {
        return width * height
    }

    Text {
        id: label
        text: "hi"
    }
}
