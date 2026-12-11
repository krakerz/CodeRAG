const fs = require("fs");

function readAll(p) {
  return fs.readFileSync(p, "utf8");
}

class Reader {
  constructor(p) {
    this.p = p;
  }

  run() {
    return readAll(this.p);
  }
}

module.exports = { readAll, Reader };
