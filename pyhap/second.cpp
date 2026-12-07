#include <cassert>
#include <pthread.h>
#include <vector>

struct Coord {
    size_t x;
    size_t y;
};

struct TreeNode {
    TreeNode(int v) : value(v) {}
    int value;
    TreeNode *left;
    TreeNode *right;
    Coord coord;
};

void traversal_order(TreeNode *root) {
    std::vector<Coord> result;
    std::vector<TreeNode *> stack;

    if (root == nullptr) {
        return;
    }

    root->coord.x = 0;
    root->coord.y = 0;
    stack.push_back(root);

    while(!stack.empty()) {
        auto node = stack.back();
        stack.pop_back();
        if(auto left = node->left; left != nullptr) {
            left->coord.x = node->coord.x + 1;
            left->coord.y = node->coord.y;
            stack.push_back(left);
        }
        if(auto right = node->right; right != nullptr) {
            right->coord.x = node->coord.x;
            right->coord.y = node->coord.y + 1;
            stack.push_back(right);
        }
    }
}


int main() {
    TreeNode *root = new TreeNode(1);
    TreeNode *n2 = new TreeNode(2);
    TreeNode *n3 = new TreeNode(3);
    TreeNode *n4 = new TreeNode(4);

    n2->left = n3;
    n2->right = n4;

    TreeNode *n5 = new TreeNode(5);
    TreeNode *n6 = new TreeNode(6);
    TreeNode *n7 = new TreeNode(7);
    n5->left = n6;
    n5->right = n7;

    root->left = n2;
    root->right = n5;

    assert(n5->coord.x == 0);
    assert(n5->coord.y == 2);

    return 0;
}
